"""Rules of the trivia question files. The server uses them, and a byte copy of this file lies in the question repository
beside tools/check.py: standard library only, Python 3.10, no import from the server's code. This file reads no file and
holds no number of a limit: they stand in limits.json and come in as `Limits`. Form of a file, ids and folders: README.md
there. Everybody can read that copy: name nothing private here."""

import heapq
import itertools
import re
import unicodedata
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any

GROUPS = ("sci", "geo", "his", "lang", "myth", "art", "space", "songs")  # in their fixed order
WRONG = 3  # `wrong` lines of a question
NEEDED = ("question", "answer", "wrong", "why", "source")
OUT_LINE = "out"
ROOT, FIRST, OUT_FILE = "questions", "first", "out.txt"
ACTIVE, OUT, KEEP = "active", "out", "keep"  # Question.state

UNKNOWN_NAME = "unknown file name, ignored"
NOT_PLAIN = "not a plain file, ignored"
WHAT = {
    "question": "the question",
    "answer": "the answer",
    "wrong": "the wrong option",
    "why": "the why text",
}


@dataclass(frozen=True)
class Limits:
    """Most characters of `question`, `answer`, one `wrong`, `why`, a `source` name and a `url`; most `sources` of a
    question; bytes of a `file`; questions in a run's `folder`; `candidates` of one look-alike search; questions `recent`
    in the overview; `matches` per candidate, percent of `share`d counted words, `letters` a counted word has at least,
    words to `skip`; characters shown of a `path`; `problems` named of one file; problem `lines` of each kind (wrong
    files, links, same question text) in one check."""

    question: int
    answer: int
    wrong: int
    why: int
    source: int
    url: int
    sources: int
    file: int
    folder: int
    candidates: int
    recent: int
    matches: int
    share: int
    letters: int
    skip: frozenset[str]
    path: int
    problems: int
    lines: int


def limits(data: Mapping[str, Any]) -> Limits:
    """The content of limits.json; ValueError when a name is missing, unknown or no whole number above 0."""
    names = {f.name for f in fields(Limits)}
    if data.keys() != names:
        raise ValueError(f"trivia limits: wrong names {sorted(names ^ data.keys())}")
    bad = [k for k, v in data.items() if k != "skip" and (type(v) is not int or v < 1)]
    if bad:
        raise ValueError(f"trivia limits: no whole number above 0: {bad}")
    return Limits(**{**data, "skip": frozenset(data["skip"])})


@dataclass(frozen=True)
class Texts:
    """`sources`: (name, link)."""

    question: str
    answer: str
    wrong: tuple[str, ...]
    why: str
    sources: tuple[tuple[str, str], ...]


Problem = tuple[int | None, str]  # line number, reason
Row = tuple[int, str]  # line number, text


# ---------------------------------------------------------------- one question


def _rows(data: bytes) -> list[Row] | None:
    """The lines that count, None when the file is not UTF-8."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    lines = ((n, line.strip()) for n, line in enumerate(re.split("\r\n|\r|\n", text), 1))
    return [(n, line) for n, line in lines if line and not line.startswith("#")]


def _control(text: str) -> bool:
    return not text.isprintable() and any(
        unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in text
    )


def _invisible(text: str) -> bool:
    return not text.isprintable() and any(unicodedata.category(ch) == "Cf" for ch in text)


def _text(value: str, what: str, most: int) -> tuple[str, str | None]:
    """(trimmed NFC text, what is wrong with it)."""
    value = unicodedata.normalize("NFC", value.strip())
    if _control(value):
        return value, f"{what} has a control character"
    if _invisible(value):
        return value, f"{what} has an invisible character"
    if not value:
        return value, f"{what} is empty"
    if len(value) > most:
        return value, f"{what} has {len(value)} characters, at most {most}"
    return value, None


def _link(value: str, most: int) -> str | None:
    """What is wrong with a link. Characters first: urlsplit drops tabs without a word."""
    if not value:
        return "the link is empty"
    if len(value) > most:
        return f"the link has {len(value)} characters, at most {most}"
    if _control(value) or value.split() != [value]:
        return "the link has a space or control character"
    if _invisible(value):
        return "the link has an invisible character"
    try:
        parts = urllib.parse.urlsplit(value)
        good = parts.scheme == "https" and bool(parts.hostname)
    except ValueError:
        good = False
    return None if good else "the link is not an https link"


def _source(value: str, limits: Limits) -> tuple[str, str, str | None]:
    """(name, link, what is wrong) of a source line: `name | link`, split at the last `|`."""
    name, bar, link = value.rpartition("|")
    if not bar:
        return "", "", "the source is not: name | link"
    name, wrong = _text(name, "the source name", limits.source)
    link = link.strip()
    return name, link, wrong or _link(link, limits.url)


def _amounts(count: Mapping[str, int], needed: Sequence[str], limits: Limits) -> list[str]:
    """What is wrong with the number of lines per name."""
    out = [f"there is no {name} line" for name in needed if not count[name]]
    wrong = count["wrong"]
    if "wrong" in needed and wrong not in (0, WRONG):
        there = "is 1 wrong line" if wrong == 1 else f"are {wrong} wrong lines"
        out.append(f"there {there}, {WRONG} needed")
    if count["source"] > limits.sources and "source" in needed:
        out.append(f"there are {count['source']} source lines, at most {limits.sources}")
    return out


def _check(
    rows: Iterable[Row], limits: Limits, needed: Sequence[str]
) -> tuple[Texts | None, bool, list[Problem]]:
    """As `parse`, for lines. Lines with a known name that is not in `needed` may stand there and are not checked."""
    names = (*NEEDED, OUT_LINE)
    texts: dict[str, list[str]] = {name: [] for name in NEEDED}
    count = dict.fromkeys(names, 0)
    links: dict[str, str] = {}
    options: set[str] = set()
    problems: list[Problem] = []
    out = False
    for n, line in rows:
        name, colon, value = (part.strip() for part in line.partition(":"))
        name = name.lower()
        if not colon or name not in names:
            reason = f"line {n} does not start with {', '.join(NEEDED)} or {OUT_LINE}"
            problems.append((None, reason))
            continue
        count[name] += 1
        if count[name] > 1 and name not in ("wrong", "source"):
            problems.append((n, f"{name} stands there twice"))
        if name == OUT_LINE:
            if value.casefold() == "no":
                problems.append((n, "delete the line to bring the question back"))
            else:
                out = True
            continue
        if name not in needed:
            continue
        if name == "source":
            text, link, wrong = _source(value, limits)
            links.setdefault(link, text)
        else:
            text, wrong = _text(value, WHAT[name], getattr(limits, name))
            texts[name].append(text)
        if wrong is None and name in ("answer", "wrong"):
            if text.casefold() in options:
                wrong = "two options are the same"
            options.add(text.casefold())
        if wrong is not None:
            problems.append((n, wrong))
    problems += [(None, reason) for reason in _amounts(count, needed, limits)]
    if problems:
        return None, out, problems
    one = {name: "".join(texts[name]) for name in ("question", "answer", "why")}
    sources = tuple((name, link) for link, name in links.items())
    return Texts(**one, wrong=tuple(texts["wrong"]), sources=sources), out, []


def parse(data: bytes, limits: Limits) -> tuple[Texts | None, bool, list[Problem]]:
    """(texts, has an `out:` line, problems) of a question file. Texts: None with any problem. A repeated link is kept
    once but counted."""
    rows = _rows(data)
    if rows is None:
        return None, False, [(None, "the file is not UTF-8 text")]
    return _check(rows, limits, NEEDED)


def several(
    data: bytes, limits: Limits, needed: Sequence[str] = NEEDED
) -> list[tuple[Texts | None, bool, list[Problem]]]:
    """As `parse`, for a file with any number of questions: every `question:` line starts the next one. `needed`: the
    names that must be there, the lines of the other names are not checked."""
    rows = _rows(data)
    if rows is None:
        return [(None, False, [(None, "the file is not UTF-8 text")])]
    blocks: list[list[Row]] = []
    for n, line in rows:
        if not blocks or line.partition(":")[0].strip().lower() == "question":
            blocks.append([])
        blocks[-1].append((n, line))
    return [_check(block, limits, needed) for block in blocks]


# ---------------------------------------------------------------- the repository


@dataclass(frozen=True)
class Question:
    """A question of the repository. `state`: ACTIVE, OUT, or KEEP: its file cannot be used, a stored question stays as
    it is. `texts`: None when its file has an error."""

    id: str
    folder: str
    state: str
    texts: Texts | None

    @property
    def group(self) -> str:
        return self.id.partition("-")[0]

    @property
    def path(self) -> str:
        return f"{ROOT}/{self.folder}/{self.id}.txt"


@dataclass(frozen=True)
class Read:
    """`problems`: lines for the reader, sorted by path, as `few` gives them."""

    questions: list[Question]
    problems: list[str]


def shown(path: str, limits: Limits) -> str:
    """A path of the repository as it may stand in a message."""
    text = "".join(ch if ch.isprintable() else "?" for ch in path)
    return text if len(text) <= limits.path else text[: limits.path - 1] + "…"


def told(path: str, limits: Limits, problem: Problem) -> str:
    """The line about a problem in a file."""
    line, reason = problem
    return f"{shown(path, limits)}{f' line {line}' if line else ''}: {reason}"


def few(lines: Iterable[str], limits: Limits) -> list[str]:
    """The first problem lines, then one that says how many more. Give it a generator: a hostile repository has more lines
    than fit into memory."""
    left = iter(lines)
    first = list(itertools.islice(left, limits.lines))
    more = sum(1 for _ in left)
    return [*first, f"and {more} more"] if more else first


def not_plain(paths: Iterable[str], limits: Limits) -> list[str]:
    """The problem lines about links and devices below questions/."""
    return few((told(path, limits, (None, NOT_PLAIN)) for path in sorted(paths)), limits)


def run_digits(folder: str) -> str | None:
    """`2701101003` for the folder of a run, `2027-01-10-1003` or `2027-01-10-1003-extra`; None for any other name."""
    start = folder.removesuffix("-extra")
    if not re.fullmatch(r"[0-9]{4}(-[0-9]{2}){2}-[0-9]{4}", start):
        return None
    try:
        datetime.strptime(start, "%Y-%m-%d-%H%M")
    except ValueError:
        return None
    return start.replace("-", "")[2:]


def _id(name: str) -> tuple[str, str] | None:
    """(digits of the run or "", number) of a file name `<id>.txt`, None for any other name."""
    found = re.fullmatch(r"([a-z]+)-(?:([0-9]{10})-)?([0-9]{1,9})\.txt", name)
    if found is None or found[1] not in GROUPS:
        return None
    return found[2] or "", found[3]


def _fits(name: str, run: str) -> bool:
    """The file name is one of a question of the folder with these digits, "" for `first`."""
    parts = _id(name)
    if parts is None or not int(parts[1]):
        return False
    digits, number = parts
    form = f"{int(number):02d}" if run else f"{int(number):03d}"[:3]
    return digits == run and number == form


def known(path: str) -> bool:
    """The whole path has the form of a question file or of the `out.txt` of a folder. Only small ASCII letters, digits,
    `-`, `.` and `/` can be in it: it is safe as a file name on every system."""
    root, _, rest = path.partition("/")
    folder, _, name = rest.partition("/")
    run = "" if folder == FIRST else run_digits(folder)
    return root == ROOT and run is not None and (name == OUT_FILE or _fits(name, run))


def read(files: Mapping[str, bytes | None], limits: Limits) -> Read:
    """Every file below questions/ by itself. `files`: path -> content, None: too large to be read. The same id in two
    folders is searched by file name over all folders, wrong ones included: none of these files is used."""
    questions: list[Question] = []
    problems = few(_judge(files, limits, questions), limits)
    return Read(questions, problems)


def _judge(
    files: Mapping[str, bytes | None], limits: Limits, questions: list[Question]
) -> Iterator[str]:
    """`read`: fills `questions`, yields the problem lines."""
    paths = sorted(path for path in files if path.startswith(f"{ROOT}/"))
    places: dict[str, list[str]] = defaultdict(list)
    for path in paths:
        name = path.rpartition("/")[2]
        if _id(name):
            places[name].append(path)

    most = limits.problems
    for path in paths:
        name = path.rpartition("/")[2]
        folder = path.split("/")[1]
        qid = name.removesuffix(".txt")
        if len(places[name]) > 1:
            if path == places[name][0]:
                others = [shown(p, limits) for p in places[name][1 : most + 1]]
                if len(places[name]) > most + 1:
                    others.append(f"{len(places[name]) - most - 1} more")
                reason = f"same id as {' and '.join(others)}, none is used"
                yield told(path, limits, (None, reason))
                questions.append(Question(qid, folder, KEEP, None))
            continue
        if not known(path):
            yield told(path, limits, (None, UNKNOWN_NAME))
            continue
        if name == OUT_FILE:
            continue
        data = files[path]
        if data is None or len(data) > limits.file:
            texts, out = None, False
            wrong: list[Problem] = [(None, f"the file has more than {limits.file} bytes")]
        else:
            texts, out, wrong = parse(data, limits)
        for problem in wrong[:most]:
            yield told(path, limits, problem)
        if len(wrong) > most:
            yield told(path, limits, (None, f"and {len(wrong) - most} more"))
        out = out or f"{ROOT}/{folder}/{OUT_FILE}" in files
        state = OUT if out else KEEP if wrong else ACTIVE
        questions.append(Question(qid, folder, state, texts))


def order(question: Question) -> tuple[bool, str, int, int]:
    """Sort key, oldest question first: by folder, group, number."""
    number = int(question.id.rpartition("-")[2])
    return question.folder != FIRST, question.folder, GROUPS.index(question.group), number


def clashes(wanted: Mapping[str, str], stored: Mapping[str, str]) -> dict[str, str]:
    """{id: id of the question that has its text} of the ids that cannot be active with the text they want. Both
    arguments: id -> key of the question text, of the ids that shall be active and of those that are now. The stored one
    keeps its text, else the lowest id has it. An id that loses goes back to its stored text, which can clash again.

    Works in rounds, each looks only at the texts that got an id back in the round before: this runs under the write lock of
    the server, and a chain of n such ids takes n rounds."""
    holders: dict[str, list[str]] = defaultdict(list)
    for qid, text in wanted.items():
        holders[text].append(qid)
    lost: dict[str, str] = {}
    texts = set(holders)
    while texts:
        beaten: list[tuple[str, str]] = []
        for text in texts:
            ids = holders[text]
            best = min([qid for qid in ids if stored.get(qid) == text] or ids)
            beaten += [(qid, best) for qid in ids if qid != best]
            holders[text] = [best]
        texts = set()
        for qid, best in beaten:
            if qid in stored and qid not in lost:
                holders[stored[qid]].append(qid)
                texts.add(stored[qid])
            lost.setdefault(qid, best)
    return lost


def same_texts(
    questions: Mapping[str, Question], lost: Mapping[str, str], limits: Limits
) -> list[str]:
    """The problem lines about `lost`, the answer of `clashes`, for the ids in `questions`."""
    return few(
        (
            told(questions[qid].path, limits, (None, f"same question text as {lost[qid]}"))
            for qid in sorted(lost)
            if qid in questions
        ),
        limits,
    )


# ---------------------------------------------------------------- comparing texts

LETTERS = str.maketrans({"đ": "d", "ø": "o", "ł": "l", "æ": "ae", "œ": "oe", "−": "-"})
THOUSANDS = re.compile(r"(?<=[0-9]),(?=[0-9]{3}(?![0-9]))")
APOSTROPHES = re.compile("['’ʼ]")
KEPT_SYMBOLS = ("Sm", "Sc", "So")
OPENING = ("Ps", "Pi")  # brackets and quotes before a word
SAME_QUESTION, SAME_ANSWER, SIMILAR = range(3)


def _fold(text: str) -> str:
    """Lower case, no accents."""
    if text.isascii():
        return text.lower()
    text = unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn").translate(LETTERS)


def _number(ch: str) -> bool:
    return unicodedata.category(ch)[0] == "N"


def _kept(before: str, ch: str, after: str) -> bool:
    if ch.isascii() and ch.isalnum():
        return True
    kind = unicodedata.category(ch)
    if ch == ".":
        return _number(before) and _number(after)
    if ch == "-":  # a minus sign, not a hyphen or a range
        starts = before.isspace() or before in "\"'" or unicodedata.category(before) in OPENING
        return starts and _number(after)
    return kind[0] in "LN" or kind in KEPT_SYMBOLS or ch in "%#"


def key(text: str) -> str:
    """Equal for two texts that differ only in case, accents, punctuation or spaces. Signs that change the meaning stay
    (`-5`, `5%`, `C#`, `1.5`), and two numbers never grow together (`1, 2` is not `12`)."""
    folded = f" {THOUSANDS.sub('', _fold(text))} "
    out: list[str] = []
    gap = False
    for before, ch, after in zip(folded, folded[1:], folded[2:], strict=False):
        if not _kept(before, ch, after):
            gap = True
            continue
        if gap and out and _number(out[-1]) and (_number(ch) or ch == "-"):
            out.append(" ")
        out.append(ch)
        gap = False
    return "".join(out) or text.strip().casefold()


def words(text: str, limits: Limits) -> set[str]:
    """The counted words: `letters` or more letters (digits are none), not in `skip`."""
    folded = APOSTROPHES.sub("", _fold(text))
    if folded.isascii():
        parts = re.findall("[a-z0-9]+", folded)
    else:
        parts = "".join(ch if unicodedata.category(ch)[0] in "LN" else " " for ch in folded).split()
    long = (w for w in parts if len(w) >= limits.letters and w not in limits.skip)
    return {w for w in long if sum(map(str.isalpha, w)) >= limits.letters}


def similar(
    stored: Iterable[Question], candidates: Sequence[tuple[str, str]], limits: Limits
) -> list[list[tuple[Question, bool]]]:
    """Per (question, answer) at most `matches` (stored question, its question text is the same), out ones included, those
    without texts not. Same question first, then same answer, then those that share `share` percent of the counted words
    of the question with fewer of them; in each class most shared words first, then newest."""
    questions, answers, wanted = defaultdict(set), defaultdict(set), defaultdict(list)
    sizes = []
    for n, (question, answer) in enumerate(candidates):
        questions[key(question)].add(n)
        answers[key(answer)].add(n)
        own = words(question, limits)
        sizes.append(len(own))
        for word in own:
            wanted[word].append(n)

    ranked = sorted((q for q in stored if q.texts is not None), key=order)
    found: list[list[tuple[int, int, int]]] = [[] for _ in candidates]
    for seq, there in enumerate(ranked):
        assert there.texts is not None
        own = words(there.texts.question, limits)
        shared = Counter(n for word in own if word in wanted for n in wanted[word])
        same = questions.get(key(there.texts.question), set())
        alike = answers.get(key(there.texts.answer), set())
        for n in {*shared, *same, *alike}:
            if n in same:
                rank = SAME_QUESTION
            elif n in alike:
                rank = SAME_ANSWER
            elif shared[n] * 100 >= limits.share * min(len(own), sizes[n]):
                rank = SIMILAR
            else:
                continue
            found[n].append((rank, -shared[n], -seq))
    return [
        [(ranked[-seq], rank == SAME_QUESTION) for rank, _, seq in best]
        for best in (heapq.nsmallest(limits.matches, hits) for hits in found)
    ]
