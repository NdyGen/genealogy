"""Re-fetch the records a fact cites and compare them with the fact.

A round's own rules ("proof or nothing") are prompt text; this reads the cited record again and compares
event, date, place and names. Per citation the outcome is one of OUTCOMES. A fact with a QUAY 3 citation
counts as proven: a contradiction there, or no QUAY 3 citation that resolves, is an error.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import hashlib
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from lineage import archive, settings, web, yearwords
from lineage.checks import normalize
from lineage.dates import parse_date
from lineage.gedcom import EVENT_LABELS, Node, Person, Tree, parse, parse_nodes
from lineage.i18n import t

SUPPORTED, PARTIAL, CONTRADICTED, UNRESOLVABLE, UNCHECKED, UNREREAD = (
    "supported", "partial", "contradicted", "unresolvable", "unchecked", "unreread",
)  # fmt: skip
OUTCOMES = (SUPPORTED, PARTIAL, CONTRADICTED, UNRESOLVABLE, UNCHECKED, UNREREAD)
FACT_TAGS = frozenset(EVENT_LABELS) | {"NAME", "FAMC"}
DELPHER_CACHE = Path.home() / ".cache" / "lineage" / "delpher"

_OA = re.compile(r"openarchieven\.nl/(?:[a-z]{2}/)?(?:record/)?([a-z0-9_]+)[:/]([0-9a-f]{8}-[0-9a-f-]{20,})", re.I)
_DELPHER = re.compile(r"(?:resolver\.kb\.nl/resolve\?urn=|[?&]identifier=)((?:ddd|MMKB\w*|KBNRC\w*|abcddd):[^&\s;,)]+)")
_SCAN = re.compile(
    r"\b(?:scan|crop|uitsnede|transkribus|rat):\s*\S+"
    r"|\S*scans/\S+\.(?:jpe?g|png|tiff?|webp)\b",
    re.I,
)
# The form leads already write for RAT protocols: "RAT <fonds> (<name>) inv. <n> p. <n> (scans <n>-<n>)".
_RAT = re.compile(r"\bRAT (\d+)\b.*?\binv\. (\w+).*?\bscans? (\d+)", re.I)
# An archive citation whose fonds stands in the source record: "inv. 145, fol. 12r, scans 0255-0256".
_SCAN_NUMBER = re.compile(r"\bscans?\s+(\d[\w-]*)", re.I)
_INVENTORY = re.compile(r"\binv\.\s*(\w+)", re.I)
# "zelf gelezen" and "eigen lezing" are how leads marked their own reading before the fixed marker.
_REREAD = re.compile(r"reread by (?:the )?lead|(?:na|her)gelezen door (?:de )?leider|zelf gelezen|eigen lezing", re.I)
_URL = re.compile(r"https?://\S+")
# A relative's statement or a document the user holds has nothing to fetch: not comparable, where any other
# free text is a reference that should resolve and does not.
_PERSONAL = re.compile(
    r"mondeling|\boral\b|told by|verteld|mededeling|opgave (?:van )?(?:de )?familie|uit de familie"
    r"|family (?:tradition|information|statement)|familieoverlevering|interview"
    r"|private (?:document|letter|collection|papers)|privé|in (?:eigen|privé)bezit|in the user's possession",
    re.I,
)
# A population-register index often names only the head of the household; the other members are on the scan.
_POPULATION = re.compile(r"bevolkingsregister|population register|gezinskaart|persoonskaart|volkstelling|census", re.I)
_YEAR = re.compile(r"\b(1[5-9]\d\d|20\d\d)\b")
# A family notice signed by the couple: "Fam. Jansen-de Wit".
_FAMILY_SIGNATURE = re.compile(r"\bfam(?:ilie)?\b\.?")
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_PLAIN_DATE = re.compile(rf"^(?:(\d{{1,2}}) )?(?:({'|'.join(_MONTHS)}) )?(\d{{3,4}})$")
_PREFIXES = frozenset({"van", "de", "der", "den", "het", "ter", "ten", "te", "la", "le", "du", "d", "v", "vd", "in", "op", "t", "s"})
# Records name a child in Latin or in an older spelling; the tree in the spoken form.
_GIVEN_FORMS = {
    "jan": "johannes", "joannes": "johannes", "johan": "johannes", "hannes": "johannes",
    "hendrik": "henricus", "hendricus": "henricus", "henrick": "henricus", "hendrick": "henricus",
    "pieter": "petrus", "peter": "petrus", "piet": "petrus",
    "willem": "wilhelmus", "guilielmus": "wilhelmus", "gulielmus": "wilhelmus",
    "adriaan": "adrianus", "ariaan": "adrianus", "arie": "adrianus",
    "jacob": "jacobus", "jacques": "jacobus", "cornelis": "cornelius", "kees": "cornelius",
    "anna": "anna", "anneke": "anna", "maria": "maria", "marie": "maria", "mie": "maria", "maeijken": "maria",
    "maaike": "maria", "mayken": "maria", "maijken": "maria", "jenneken": "johanna",
    "theuntje": "antonia", "teuntje": "antonia", "toontje": "antonia", "dingena": "dimpna", "dina": "dimpna",
    "catharina": "catharina", "catrina": "catharina", "trijntje": "catharina",
    "elisabeth": "elisabeth", "lijsbeth": "elisabeth", "isabella": "elisabeth",
    "johanna": "johanna", "jenneke": "johanna", "jantje": "johanna",
    "gerrit": "gerardus", "gerard": "gerardus", "dirk": "theodorus", "dirck": "theodorus",
    "klaas": "nicolaas", "nicolaus": "nicolaas", "claes": "nicolaas",
    "huibert": "hubertus", "hubert": "hubertus", "antonie": "antonius", "antoon": "antonius",
    "francis": "franciscus", "frans": "franciscus", "michiel": "michael", "lambert": "lambertus",
}  # fmt: skip
# Record event types that are the same event as the GEDCOM tag, and ones that bound it (baptism after birth).
_SAME = {
    "BIRT": {"Geboorte"}, "CHR": {"Doop"}, "BAPM": {"Doop"}, "DEAT": {"Overlijden"},
    "BURI": {"Begraven"}, "MARR": {"Huwelijk", "Trouwen"}, "MARB": {"Ondertrouw"}, "ENGA": {"Ondertrouw"},
}  # fmt: skip
_NEAR = {
    "BIRT": ({"Doop"}, 0, 400), "CHR": ({"Geboorte"}, -400, 0), "BAPM": ({"Geboorte"}, -400, 0),
    "DEAT": ({"Begraven"}, 0, 30), "BURI": ({"Overlijden"}, -30, 0),
    "MARR": ({"Ondertrouw"}, -120, 0), "MARB": ({"Huwelijk", "Trouwen"}, 0, 120),
}  # fmt: skip
_PRINCIPAL = {
    "Geboorte": {"Kind"}, "Doop": {"Kind", "Dopeling"}, "Overlijden": {"Overledene"},
    "Begraven": {"Overledene"}, "Huwelijk": {"Bruidegom", "Bruid"}, "Trouwen": {"Bruidegom", "Bruid"},
    "Ondertrouw": {"Bruidegom", "Bruid"},
}  # fmt: skip
# Some indexes date and place a record by another event and give those of the event itself in a remark
# ("Datum begraven: 31-01-1801<br />Plaats begraven: ..." on a burial dated by the death).
_REMARK_EVENT = {"BURI": "begraven", "CHR": "dopen", "BAPM": "dopen", "MARR": "trouwen", "MARB": "ondertrouw"}
_PARENT_ROLES = re.compile(r"^(?:Vader|Moeder)\b", re.I)
_CHILD_ROLES = {"Kind", "Dopeling", "Bruidegom", "Bruid", "Overledene", "Geregistreerde"}


@dataclass
class Citation:
    source: str
    page: str
    quay: str
    note: str

    @property
    def text(self) -> str:
        return f"{self.page}\n{self.note}"


@dataclass
class Fact:
    owner: str
    tag: str
    node: Node
    citations: list[Citation]

    @property
    def label(self) -> str:
        return f"{self.owner} {self.tag}" + (f" @{self.node.value.strip('@')}@" if self.tag == "FAMC" else "")


@dataclass
class Check:
    fact: Fact
    citation: Citation
    ref: str
    outcome: str
    details: list[str] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)


LINKS = ("independent", "single", "weak", "none")


@dataclass
class Result:
    checks: list[Check] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    links: collections.Counter = field(default_factory=collections.Counter)

    def counts(self) -> dict[str, int]:
        found = collections.Counter(c.outcome for c in self.checks)
        return {o: found[o] for o in OUTCOMES}

    def summary(self) -> str:
        counts = self.counts()
        line = t(
            "verify: {total} citations: {supported} supported, {partial} partly, {contradicted} contradicted, "
            "{unresolvable} unresolvable, {unchecked} not comparable, {unreread} scans without reread marker",
            total=len(self.checks), **counts,
        )  # fmt: skip
        if self.links:
            line += t(
                "; new parent links: {independent} on independent records, {single} on one record only "
                "(child known only from it), {weak} on one record while others do not confirm, "
                "{none} without an index record naming child and parent",
                **{k: self.links[k] for k in LINKS},
            )  # fmt: skip
        return line

    def text(self) -> str:
        lines = [f"ERROR: {m}" for m in self.errors] + [f"WARNING: {m}" for m in self.warnings]
        return "\n".join([*lines, self.summary()])


# --- facts and citations ------------------------------------------------------------------------------------


def _citations(node: Node) -> list[Citation]:
    found = []
    for sour in node.all("SOUR"):
        notes = "\n".join(n.value for n in sour.all("NOTE"))
        found.append(Citation(sour.value.strip("@ "), sour.value_of("PAGE") or sour.value, sour.value_of("QUAY"), notes))
    return found


def _serial(node: Node) -> str:
    return f"{node.level} {node.tag} {node.value}\n" + "".join(_serial(c) for c in node.children)


def facts(text: str) -> list[Fact]:
    found = []
    for record in parse_nodes(text, []):
        if record.tag not in ("INDI", "FAM") or not record.xref:
            continue
        for child in record.children:
            if child.tag in FACT_TAGS and (cites := _citations(child)):
                found.append(Fact(record.xref, child.tag, child, cites))
    return found


def changed_facts(old: str, new: str) -> list[Fact]:
    """Facts of `new` whose structure, citations included, is not in `old` for the same record."""
    before: dict[str, set[str]] = collections.defaultdict(set)
    for fact in facts(old) if old else []:
        before[fact.owner].add(_serial(fact.node))
    return [f for f in facts(new) if _serial(f.node) not in before[f.owner]]


def reference(citation: Citation) -> tuple[str, str]:
    """(kind, reference) of a citation; kind is oa, delpher, scan, url or '' for free text."""
    if m := _OA.search(citation.page):
        return "oa", f"{m[1].lower()}:{m[2].lower()}"
    if m := _DELPHER.search(citation.page):
        return "delpher", m[1]
    if m := _RAT.search(citation.page):
        return "scan", f"rat:{m[1]}-{m[2]}/{m[3]}"
    if m := _SCAN.search(citation.text):
        return "scan", m[0]
    if (m := _SCAN_NUMBER.search(citation.page)) and not _URL.search(citation.page):
        inventory = _INVENTORY.search(citation.page)
        return "scan", f"{citation.source}:{inventory[1] if inventory else ''}/{m[1]}"
    if m := _URL.search(citation.page):
        return "url", m[0].rstrip(".,;)")
    return "", ""


# --- comparing ----------------------------------------------------------------------------------------------


def _tokens(text: str) -> list[str]:
    return re.sub(r"[^a-z]+", " ", normalize(text)).split()


def _given_key(word: str) -> str:
    return _GIVEN_FORMS.get(word, word)


def _similar(a: str, b: str) -> bool:
    return a == b or (len(a) > 2 and len(b) > 2 and SequenceMatcher(None, a, b).ratio() >= 0.8)


def _given_matches(person: Person, record_name: str) -> bool:
    given = [_given_key(w) for w in _tokens(person.given)]
    return bool(given) and any(_similar(given[0], _given_key(w)) for w in _tokens(record_name))


def name_score(person: Person, record_name: str) -> int:
    """2: given name and surname match, 1: one of them, 0: neither."""
    words = _tokens(record_name)
    if not words:
        return 0
    given = [_given_key(w) for w in _tokens(person.given)]
    given_ok = bool(given) and any(_similar(given[0], _given_key(w)) for w in words)
    surname = "".join(w for w in _tokens(person.surname) if w not in _PREFIXES)
    tails = {"".join(w for w in words[i:] if w not in _PREFIXES) for i in range(1, len(words))}
    surname_ok = bool(surname) and any(_similar(surname, tail) for tail in tails if tail)
    return int(given_ok) + int(surname_ok)


def _best(person: Person, record: archive.Record, roles: set[str] | None = None) -> tuple[int, archive.RecordPerson | None]:
    # On a tie the given name decides: a mother shares the record with a child bearing the father's surname.
    best: tuple[int, archive.RecordPerson | None] = (0, None)
    for candidate in record.persons:
        if roles is not None and candidate.role not in roles:
            continue
        score = name_score(person, candidate.name)
        tie = score == best[0] and score and best[1] and not _given_matches(person, best[1].name)
        if score > best[0] or (tie and _given_matches(person, candidate.name)):
            best = (score, candidate)
    return best


def _find(person: Person, record: archive.Record, tree: Tree) -> tuple[int, archive.RecordPerson | None]:
    """The record person who is `person`; a wife is often only "the wife of <husband>"."""
    score, found = _best(person, record)
    if found:
        return score, found
    principal = _PRINCIPAL.get(record.event, set())
    for family in tree.spouse_families(person.id):
        partner = tree.partner(family, person.id)
        if partner and (match := _best(partner, record))[0] == 2:
            others = [p for p in record.persons if p is not match[1] and p.role in principal]
            return 1, (others[0] if others else match[1] if match[1].role in principal else None)
    return 0, None


def _years(age: str) -> int | None:
    """An age in whole years: "75", "75 jaar"; None for "3 maanden" or nothing."""
    m = re.match(r"\s*(\d{1,3})\s*(?:j|jaar|jaren|years?)?\.?\s*$", age or "", re.I)
    return int(m[1]) if m else None


def _plain(raw: str) -> tuple[int | None, int | None, int] | None:
    if m := _PLAIN_DATE.match(raw.strip().upper()):
        return (int(m[1]) if m[1] else None, _MONTHS.index(m[2]) + 1 if m[2] else None, int(m[3]))
    return None


def _date_text(parts: tuple[int | None, int | None, int | None]) -> str:
    return "-".join(str(p) for p in parts if p)


def _days(parts: tuple[int | None, int | None, int | None]) -> int | None:
    day, month, year = parts
    if not (day and month and year):
        return None
    try:
        return dt.date(year, month, day).toordinal()
    except ValueError:
        return None


def compare_date(raw: str, record: tuple[int | None, int | None, int | None]) -> bool | None:
    """True when the record date fits the fact date, False when it cannot, None when nothing to compare."""
    if not raw or not record[2]:
        return None
    if plain := _plain(raw):
        return all(a is None or b is None or a == b for a, b in zip(plain, record, strict=True))
    date = parse_date(raw)
    if date.earliest is None and date.latest is None:
        return None
    return (date.earliest is None or record[2] >= date.earliest) and (date.latest is None or record[2] <= date.latest)


def _near(raw: str, record: tuple[int | None, int | None, int | None], low: int, high: int) -> bool | None:
    """The record's event lies between low and high days after the fact's event."""
    plain = _plain(raw)
    if plain is None:
        # A range ("BEF 13 JAN 1733", from the baptism) only bounds the year.
        date = parse_date(raw) if raw else None
        if not date or not record[2] or (date.earliest is None and date.latest is None):
            return None
        return (date.earliest is None or record[2] >= date.earliest - 1) and (
            date.latest is None or record[2] <= date.latest + 1
        )
    fact, other = _days(plain), _days(record)
    if fact is None or other is None:
        return low // 365 - 1 <= record[2] - plain[2] <= high // 365 + 1 if record[2] else None
    return low <= other - fact <= high


def _place_key(text: str) -> str:
    return "".join(_tokens(text.split(",")[0]))


def compare_place(fact: str, record: str) -> bool | None:
    a, b = _place_key(fact), _place_key(record)
    if not a or not b:
        return None
    return a in b or b in a or _similar(a, b)


@dataclass
class _Comparison:
    agree: list[str] = field(default_factory=list)
    differ: list[tuple[str, str]] = field(default_factory=list)
    conflict: list[str] = field(default_factory=list)
    uncomparable: list[str] = field(default_factory=list)

    def miss(self, kind: str, detail: str) -> None:
        """A difference that is no contradiction; kind is one of KINDS, so a report can name the category."""
        self.differ.append((kind, detail))

    def outcome(self) -> str:
        if self.conflict:
            return CONTRADICTED
        if self.differ:
            return PARTIAL
        return SUPPORTED if self.agree else UNCHECKED

    def details(self) -> list[str]:
        return list(dict.fromkeys(self.conflict + [d for _, d in self.differ] + self.uncomparable))

    def kinds(self) -> list[str]:
        return list(dict.fromkeys(k for k, _ in self.differ))


def kind_label(kind: str) -> str:
    return {
        "name": t("name"), "surname": t("surname"), "given name": t("given name"), "date": t("date"),
        "year": t("year"), "place": t("place"), "occupation": t("occupation"), "residence": t("residence"),
        "birth": t("birth"), "age": t("age"), "parent": t("parent"), "child": t("child"),
    }.get(kind, kind)  # fmt: skip


def _fact_persons(fact: Fact, tree: Tree) -> list[Person]:
    if fact.owner in tree.persons:
        return [tree.persons[fact.owner]]
    family = tree.families.get(fact.owner)
    return [tree.persons[p] for p in family.partners if p in tree.persons] if family else []


def _remarked(record: archive.Record, tag: str, field: str) -> str:
    if tag not in _REMARK_EVENT:
        return ""
    pattern = re.compile(rf"\b{field} {_REMARK_EVENT[tag]}:\s*([^<\n]+)", re.I)
    found = next((m for remark in record.remarks if (m := pattern.search(remark))), None)
    return found[1].strip() if found else ""


def remark_date(record: archive.Record, tag: str) -> tuple[int, int, int] | None:
    found = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", _remarked(record, tag, "Datum"))
    return (int(found[1]), int(found[2]), int(found[3])) if found else None


def compare_record(fact: Fact, record: archive.Record, tree: Tree) -> _Comparison:
    c = _Comparison()
    if fact.tag == "FAMC":
        return _compare_link(fact, record, tree, c)
    persons = _fact_persons(fact, tree)
    if fact.tag == "NAME" and persons:
        # An alternative NAME (aka) is compared as written, not the person's first name.
        given, _, rest = fact.node.value.partition("/")
        persons = [dataclasses.replace(persons[0], given=given.strip(), surname=rest.split("/")[0].strip())]
    date_raw = fact.node.value_of("DATE")
    place = fact.node.value_of("PLAC")
    principal_roles = _PRINCIPAL.get(record.event, set())
    matches = {person.id: _find(person, record, tree) for person in persons}
    # A remarriage names the first partner as "earlier husband": the record proves who, not when.
    family = fact.owner in tree.families
    other_marriage = family and any(found and found.role not in principal_roles for _, found in matches.values())
    # A grandson named after his grandfather marries someone with a name like his grandmother's.
    half_couple = family and any(score < 2 for score, _ in matches.values())
    for person in persons:
        score, found = matches[person.id]
        if not found:
            if _POPULATION.search(record.source_type) and len(record.persons) == 1 and fact.tag != "NAME":
                c.uncomparable.append(t("index names the head of the household only"))
            else:
                c.miss("name", t("{name} not found in the record", name=person.name))
            continue
        if other_marriage:
            c.agree.append("name")
            continue
        principal = found.role in principal_roles
        namesakes = sum(name_score(person, p.name) == score for p in record.persons) > 1
        if fact.tag in _SAME and principal and record.event in _SAME[fact.tag]:
            match = compare_date(date_raw, record.date_parts)
            if match is False and (remarked := remark_date(record, fact.tag)):
                match = compare_date(date_raw, remarked)
            if match is False:
                # Burial registers often index the day the burial was reported, a few days off; marriage
                # indexes the banns or the betrothal, weeks before the wedding; and a person found on half a
                # name, or next to a namesake (a son named after his father), may be someone else.
                low = -60 if fact.tag == "MARR" else -10
                close = _near(date_raw, record.date_parts, low, 10) or score < 2 or namesakes or half_couple
                detail = t("date: {fact} in the tree, {record} in the record",
                           fact=date_raw, record=_date_text(record.date_parts))
                if close:
                    c.miss("date", detail)
                else:
                    c.conflict.append(detail)
            elif match:
                c.agree.append("date")
            same_place = compare_place(place, record.place)
            if same_place is False and (remarked_place := _remarked(record, fact.tag, "Plaats")):
                same_place = compare_place(place, remarked_place)
            if same_place is False:
                c.miss("place", t("place: {fact} in the tree, {record} in the record", fact=place, record=record.place))
            elif same_place:
                c.agree.append("place")
        elif fact.tag in _NEAR and principal and record.event in _NEAR[fact.tag][0]:
            _, low, high = _NEAR[fact.tag]
            match = _near(date_raw, record.date_parts, low, high)
            if match is False:
                c.miss("date", t("date: {fact} in the tree does not fit {event} {record} in the record",
                                  fact=date_raw, event=record.event, record=_date_text(record.date_parts)))
            elif match:
                c.agree.append("date")
        elif fact.tag in ("BIRT", "CHR", "BAPM") and found.birth_date[2]:
            if compare_date(date_raw, found.birth_date) is False:
                c.miss("birth", t("birth: {fact} in the tree, {record} in the record",
                                  fact=date_raw, record=_date_text(found.birth_date)))
            else:
                c.agree.append("birth")
        elif fact.tag == "BIRT" and _years(found.age) is not None and record.date_parts[2]:
            born = record.date_parts[2] - _years(found.age)
            if compare_date(date_raw, (None, None, born)) is False and compare_date(date_raw, (None, None, born - 1)) is False:
                c.miss("age", t("age: {age} in the record ({year}) points to birth in {born}, the tree has {fact}",
                                  age=found.age, year=record.date_parts[2], born=born, fact=date_raw))
            else:
                c.agree.append("age")
        elif fact.tag == "OCCU" and fact.node.value:
            if _similar_text(fact.node.value, found.profession):
                c.agree.append("occupation")
            elif found.profession:
                c.miss("occupation", t("occupation: {fact} in the tree, {record} in the record",
                                  fact=fact.node.value, record=found.profession))
        elif fact.tag == "RESI" and place:
            if compare_place(place, found.residence or record.place):
                c.agree.append("residence")
            elif found.residence:
                c.miss("residence", t("residence: {fact} in the tree, {record} in the record",
                                  fact=place, record=found.residence))
        elif fact.tag == "NAME" and score == 2:
            c.agree.append("name")
        elif fact.tag == "NAME":
            c.miss("name", t("name: {fact} in the tree, {record} in the record", fact=person.name, record=found.name))
    return c


def _similar_text(a: str, b: str) -> bool:
    x, y = "".join(_tokens(a)), "".join(_tokens(b))
    return bool(x and y) and (x in y or y in x or _similar(x, y))


def _compare_link(fact: Fact, record: archive.Record, tree: Tree, c: _Comparison) -> _Comparison:
    child = tree.persons.get(fact.owner)
    family = tree.families.get(fact.node.value.strip("@ "))
    if not child or not family:
        return c
    _, found = _best(child, record, _CHILD_ROLES)
    if not found:
        c.miss("child", t("child {name} not found in the record", name=child.name))
        return c
    parent_roles = {p.role for p in record.persons if _PARENT_ROLES.match(p.role)}
    for pid in family.partners:
        parent = tree.persons.get(pid)
        if not parent:
            continue
        _, match = _best(parent, record, parent_roles)
        if match:
            c.agree.append(match.role)
        else:
            c.miss("parent", t("parent {name} not found in the record", name=parent.name))
    return c


# --- sources ------------------------------------------------------------------------------------------------


def delpher_text(urn: str, offline: bool = False) -> str:
    cache = DELPHER_CACHE / (hashlib.sha1(urn.encode()).hexdigest() + ".xml")
    if cache.exists():
        return cache.read_text(encoding="utf-8")
    if offline:
        raise archive.NotCached(urn)
    data = web.fetch(f"https://resolver.kb.nl/resolve?urn={urn}:ocr").decode("utf-8", "replace")
    if "<text" not in data[:500]:
        raise web.WebError(t("{urn}: no OCR text", urn=urn))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(data, encoding="utf-8")
    return data


def _spelling(word: str) -> str:
    """One form for spellings a newspaper or its OCR varies: ij/y, ck/k, ph/f, z/s, dt/t, single or double."""
    for a, b in (("ij", "y"), ("ck", "k"), ("ph", "f"), ("z", "s"), ("dt", "t")):
        word = word.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", word)


def _surname_key(person: Person) -> str:
    return _spelling("".join(w for w in _tokens(person.surname) if w not in _PREFIXES))


def _call_names() -> dict[str, str]:
    try:
        return settings.current().call_names
    except settings.ConfigError:
        return {}


def _given_in(person: Person, words: set[str]) -> bool:
    """The given name, a Latin or spoken form of it, a spelling variant, the tree's nickname or a call name
    the project lists for it."""
    given = _tokens(person.given)[:1]
    if not given:
        return True
    key, calls = _given_key(given[0]), _call_names()
    nick = set(_tokens(person.nickname))
    for word in words:
        if word in nick or _given_key(word) == key or _spelling(word) == _spelling(given[0]):
            return True
        if (call := calls.get(word)) and _given_key(call) == key:
            return True
    return False


def _signed_by_couple(persons: list[Person], tokens: list[str]) -> bool:
    """A notice signed "Fam. A-B" names a couple by both surnames and no given name."""
    if len(persons) != 2:
        return False
    a, b = (_surname_key(p) for p in persons)
    if not a or not b:
        return False
    for i, word in enumerate(tokens):
        if word in ("fam", "familie"):
            signed = _spelling("".join(w for w in tokens[i + 1 : i + 8] if w not in _PREFIXES))
            if (a in signed and b in signed.replace(a, "", 1)) or (b in signed and a in signed.replace(b, "", 1)):
                return True
    return False


def compare_text(fact: Fact, text: str, tree: Tree, citation: Citation | None = None) -> _Comparison:
    """A newspaper is no index: look for the names and the year in its OCR text."""
    c = _Comparison()
    plain = re.sub(r"<[^>]+>", " ", text)
    tokens = _tokens(plain)
    words = set(tokens)
    joined = _spelling("".join(tokens))
    persons = _fact_persons(fact, tree) or [p for p in [tree.persons.get(fact.owner)] if p]
    couple = fact.owner in tree.families and _signed_by_couple(persons, tokens)
    if couple:
        c.agree.append("couple")
    for person in persons:
        surname = _surname_key(person)
        if surname and surname in joined:
            c.agree.append("surname")
        elif surname:
            c.miss("surname", t("{name}: surname not in the OCR text", name=person.name))
        if not couple and not _given_in(person, words):
            c.miss("given name", t("{name}: given name not in the OCR text", name=person.name))
    date = parse_date(fact.node.value_of("DATE")) if fact.node.value_of("DATE") else None
    if date and date.year:
        # A notice gives day and month; the year is the issue's, which the citation names.
        issue = set(_YEAR.findall(_URL.sub(" ", citation.page))) if citation else set()
        if str(date.year) in plain or str(date.year) in issue:
            c.agree.append("year")
        else:
            c.miss("year", t("year {year} not in the OCR text", year=date.year))
    return c


def check_citation(fact: Fact, citation: Citation, tree: Tree, offline: bool = False) -> Check:
    kind, ref = reference(citation)
    if kind == "oa":
        try:
            record = archive.show(ref, offline=offline)
        except archive.NotCached:
            return Check(fact, citation, ref, UNCHECKED, [t("not in the cache")])
        except archive.RecordNotFound as exc:
            return Check(fact, citation, ref, UNRESOLVABLE, [str(exc)])
        except archive.ArchiveError as exc:
            return Check(fact, citation, ref, UNCHECKED, [str(exc)])
        comparison = compare_record(fact, record, tree)
        return Check(fact, citation, ref, comparison.outcome(), comparison.details(), comparison.kinds())
    if kind == "delpher":
        try:
            text = delpher_text(ref, offline)
        except (archive.NotCached, web.WebError) as exc:
            return Check(fact, citation, ref, UNCHECKED, [str(exc)])
        comparison = compare_text(fact, text, tree, citation)
        return Check(fact, citation, ref, comparison.outcome(), comparison.details(), comparison.kinds())
    if kind == "scan":
        reread = _REREAD.search(citation.text) or _REREAD.search("\n".join(n.value for n in fact.node.all("NOTE")))
        return Check(fact, citation, ref, UNCHECKED if reread else UNREREAD)
    if kind == "url":
        return Check(fact, citation, ref, UNCHECKED)
    source = tree.sources.get(citation.source)
    where = " ".join([citation.text, *([source.title, source.publication] if source else [])])
    if _PERSONAL.search(where):
        return Check(fact, citation, citation.page[:60], UNCHECKED,
                     [t("no reference to check (an oral statement or a private document)")])
    return Check(fact, citation, citation.page[:60], UNRESOLVABLE)


def verify(old: str, new: str, offline: bool = False, everything: bool = False) -> Result:
    """Check the facts `new` adds or changes against `old` (every fact with `everything`)."""
    tree = parse(new)
    result = Result()
    by_owner: dict[str, list[Fact]] = collections.defaultdict(list)
    for fact in facts(new):
        by_owner[fact.owner].append(fact)
    for fact in facts(new) if everything else changed_facts(old, new):
        checks = [check_citation(fact, c, tree, offline) for c in fact.citations]
        result.checks += checks
        _judge(fact, checks, result)
    for link in parent_links(new, None if everything else old):
        if not any(c.quay == "1" for c in link.citations):
            _judge_link(link, by_owner[link.owner], tree, offline, result)
    return result


def parent_links(new: str, old: str | None) -> list[Fact]:
    """FAMC links of `new`, cited or not, that `old` does not have (all of them without `old`). Most links in
    a tree carry no citation of their own: the baptism cited at the birth is their evidence."""
    def links(text: str) -> dict[tuple[str, str], Node]:
        return {
            (record.xref, child.value.strip("@ ")): child
            for record in parse_nodes(text, [])
            if record.tag == "INDI" and record.xref
            for child in record.all("FAMC")
        }

    before = links(old) if old else {}
    return [Fact(owner, "FAMC", node, _citations(node)) for (owner, fam), node in links(new).items()
            if (owner, fam) not in before]  # fmt: skip


def _records(cited: list[Fact], offline: bool) -> list[archive.Record]:
    refs = dict.fromkeys(ref for f in cited for c in f.citations if (ref := reference(c))[0] == "oa")
    found = []
    for _, ref in refs:
        try:
            found.append(archive.show(ref, offline=offline))
        except archive.ArchiveError:
            continue
    return found


def link_support(fact: Fact, cited: list[Fact], tree: Tree, offline: bool = False) -> tuple[int, int, bool]:
    """(records naming child and parent, other records of the child that could confirm the birth, whether one
    of those confirms the child's age, birth date or birthplace). Two copies of one baptism (two archives
    indexing the same register) count once. A record without age, birth date or birthplace (a burial, a
    notarial deed), a record of the same kind as a linking one (another index of the baptism), a half match
    on the name, or a child whose birth the tree does not know, can confirm nothing and does not count."""
    child = tree.persons.get(fact.owner)
    family = tree.families.get(fact.node.value.strip("@ "))
    if not child or not family:
        return 0, 0, False
    parents = [tree.persons[p] for p in family.partners if p in tree.persons]
    linking: dict[tuple, archive.Record] = {}
    others: list[tuple[archive.Record, archive.RecordPerson, int]] = []
    for record in _records(cited, offline):
        score, found = _find(child, record, tree)
        if not found:
            continue
        roles = {p.role for p in record.persons if _PARENT_ROLES.match(p.role)}
        if any(_best(parent, record, roles)[1] for parent in parents):
            linking[(record.event, record.date_parts)] = record
        else:
            others.append((record, found, score))
    born = _birth(child, list(linking.values()))
    kinds = {r.event for r in linking.values()}
    telling = [
        (r, p) for r, p, score in others
        if born[0] and score == 2 and r.event not in kinds and _telling(born, r, p)
    ]  # fmt: skip
    return len(linking), len(telling), any(_confirms(born, r, p) for r, p in telling)


def _birth(child: Person, linking: list[archive.Record]) -> tuple[str, str]:
    """(GEDCOM date, place) of the child's birth: from the tree, else from the baptism that names the parents."""
    baptism = next((r for r in linking if r.event in ("Doop", "Geboorte") and r.date_parts[2]), None)
    if (birth := child.event("BIRT", "CHR", "BAPM")) and birth.date:
        return birth.date.raw, birth.place or (baptism.place if baptism else "")
    if baptism:
        return " ".join(str(p) for p in baptism.date_parts[2:]), baptism.place
    return "", ""


def _telling(born: tuple[str, str], record: archive.Record, found: archive.RecordPerson) -> bool:
    """Whether the record could confirm the birth: it gives a birth date, a birthplace the tree can compare,
    or an age with a dated record; and its birth date is not decades off (a father of the same name)."""
    year = parse_date(born[0]).year if born[0] else None
    if found.birth_date[2] and year and abs(found.birth_date[2] - year) > 15:
        return False
    return bool(found.birth_date[2] or (found.birth_place and born[1])
                or (_years(found.age) is not None and record.date_parts[2]))  # fmt: skip


def _confirms(born: tuple[str, str], record: archive.Record, found: archive.RecordPerson) -> bool:
    raw, place = born
    if not raw:
        return False
    if found.birth_date[2] and compare_date(raw, found.birth_date):
        return True
    if found.birth_place and compare_place(place, found.birth_place):
        return True
    if _years(found.age) is not None and record.date_parts[2]:
        born = record.date_parts[2] - _years(found.age)
        return bool(compare_date(raw, (None, None, born)) or compare_date(raw, (None, None, born - 1)))
    return False


def _judge_link(fact: Fact, cited: list[Fact], tree: Tree, offline: bool, result: Result) -> None:
    """A proven parent link needs two independent records: two that name child and parents, or one that does
    and another record of the child that agrees on age, birth date or birthplace. One record and nothing else
    about the child is a child known only from the baptism: nothing to identify. No Open Archieven record
    naming child and parent ("none") may still rest on a scan; part one of verify judges those citations."""
    linking, others, confirmed = link_support(fact, [fact, *cited], tree, offline)
    if not linking:
        result.links["none"] += 1
    elif linking >= 2 or confirmed:
        result.links["independent"] += 1
    elif not others:
        result.links["single"] += 1
    else:
        result.links["weak"] += 1
        result.errors.append(t(
            "{fact}: link on one record naming the parents; the other records of the child do not "
            "confirm age, birth date or birthplace: QUAY 1 with a NOTE, or cite a second record",
            fact=fact.label,
        ))  # fmt: skip


_YEAR_READING = re.compile(r"[\"“„]([^\"“”„\n]{4,80})[\"”]\s*=\s*(\d{3,4})\b")


def year_readings(texts: dict[str, str]) -> list[str]:
    """Year words with a conversion, as the scan reader writes them ("1700 Zeeven entagtig" = 1787), where
    the words give another year than the conversion."""
    found = []
    for where, text in texts.items():
        for m in _YEAR_READING.finditer(text):
            value = yearwords.parse(m[1])
            if value and value != int(m[2]):
                found.append(t(
                    "{where}: \"{words}\" is {value}, not {year}", where=where, words=m[1], value=value, year=m[2],
                ))  # fmt: skip
    return found


def _judge(fact: Fact, checks: list[Check], result: Result) -> None:
    proven = [c for c in checks if c.citation.quay == "3"]
    for check in checks:
        where = f"{fact.label} ({check.ref or '?'})"
        detail = "; ".join(check.details)
        if check.outcome == CONTRADICTED:
            target = result.errors if check.citation.quay == "3" else result.warnings
            target.append(t("{where}: the record contradicts the fact: {detail}", where=where, detail=detail))
        elif check.outcome == PARTIAL:
            kinds = ", ".join(kind_label(k) for k in check.kinds)
            result.warnings.append(t("{where}: partly supported ({kinds}): {detail}", where=where, kinds=kinds,
                                     detail=detail))
        elif check.outcome == UNREREAD:
            result.warnings.append(t("{where}: rests on a scan without the lead's reread marker", where=where))
    # An oral statement is not comparable, and cannot carry a proven fact either.
    if proven and all(c.outcome == UNRESOLVABLE or not reference(c.citation)[0] for c in proven):
        result.errors.append(t("{fact}: proven (QUAY 3), but no citation resolves to a record, scan or URL",
                               fact=fact.label))


TSV_COLUMNS = ("record", "fact", "quay", "reference", "outcome", "kinds", "details")


def tsv(result: Result) -> str:
    rows = ["\t".join(TSV_COLUMNS)]
    for c in result.checks:
        values = (c.fact.owner, c.fact.label.split(" ", 1)[1], c.citation.quay, c.ref, c.outcome,
                  ", ".join(c.kinds), "; ".join(c.details))
        rows.append("\t".join(v.replace("\t", " ").replace("\n", " ") for v in values))
    return "\n".join(rows) + "\n"
