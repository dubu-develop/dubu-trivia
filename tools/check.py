"""Check script of the trivia questions, for the weekly routine and a session of the owner. Run it from the top folder of
the repository. It copies the question files of the branch `questions` into the folder bank/, which belongs to no branch,
and brings changes made there back to that branch. The rules are in rules.py, their numbers in limits.json, both beside
this file. Every problem is one line, then the exit code is 1.

The branch `questions` is never checked out and nothing on it is believed: a path goes to the disk only when `rules.known`
says yes, and everything else on the branch is seen by name, mode and hash only."""

import functools
import hashlib
import json
import os
import subprocess
import sys
from collections import namedtuple

sys.dont_write_bytecode = True  # else each run leaves a tools/__pycache__ behind

import rules  # noqa: E402

USAGE = """usage, from the top folder of the repository:
  check.py get                             the newest questions into bank/, own changes there stay
  check.py overview                        active questions per group, the newest questions
  check.py like <file>                     stored questions that look like those of the file
  check.py add <folder> <group> <file>     store the new questions of the file in a run's folder
  check.py all                             check every question file
  check.py drop <path>                     take back an own change in bank/, the path as get names it
  check.py push <file>                     own changes in bank/ to the branch, the file holds the commit message
  check.py clean                           names of everything on the branch that is no question
  check.py clean <commit>                  take all that away, only if the branch is still at this commit"""

BANK = "bank"
BRANCH = "refs/heads/questions"  # always the full name: a tag can have the short one
# refs of this script: the last fetch, the commit bank/ was made from, the commit a get or push is on its way to
NEWEST, BANKED, NEXT = "refs/trivia/newest", "refs/trivia/bank", "refs/trivia/next"
# The commit to push stands in a ref of its own. A push with `*` goes to exactly the branch; git refuses one to the name
# BRANCH as soon as somebody makes a tag or branch refs/heads/questions, whose full name only ends in it.
OUTBOX, TO_BRANCH = "refs/trivia/push/questions", "refs/trivia/push/*:refs/heads/*"
AUTHOR, MAIL = "dubu-trivia", "dubu-develop@users.noreply.github.com"
PLAIN, FOLDER, LINK, SUBMODULE = ("100644", "100755"), "040000", "120000", "160000"  # git's modes

# What stands in a commit. `good`: {path: (mode, hash)} of the only files that ever come into bank/, `foreign`: {path: mode}
# of everything else, `shared`: {folder of a run: (number of its other names, folder of a run that has them too)}
Found = namedtuple("Found", "good foreign shared")


class Stop(Exception):
    """Ends a command with one problem line."""


# ---------------------------------------------------------------- reading


def load(root, limits):
    """({path: content} below questions/, problem lines). Links are never followed."""
    files, odd = {}, []
    for folder, names, plain in os.walk(os.path.join(root, rules.ROOT)):
        for name in names + plain:
            full = os.path.join(folder, name)
            path = os.path.relpath(full, root).replace(os.sep, "/")
            if os.path.islink(full):
                odd.append(path)
            elif name in plain:
                with open(full, "rb") as f:
                    files[path] = f.read(limits.file + 1)  # one byte too many is enough to see
    return files, rules.not_plain(odd, limits)


def judge(root, limits):
    """(questions as read, the active ones among them that can be used, problem lines)."""
    files, problems = load(root, limits)
    found = rules.read(files, limits)
    active = {q.id: q for q in found.questions if q.state == rules.ACTIVE}
    lost = rules.clashes({i: rules.key(q.texts.question) for i, q in active.items()}, {})
    problems += found.problems
    problems += rules.same_texts(active, lost, limits)
    return found.questions, [q for i, q in active.items() if i not in lost], problems


def given(file, limits, needed=rules.NEEDED):
    """(texts of the questions of an input file, problem lines)."""
    try:
        with open(file, "rb") as f:
            blocks = rules.several(f.read(), limits, needed)
    except OSError as e:
        return [], [f"{file}: {e.strerror}"]
    if not blocks:
        return [], [f"{file}: there is no question"]
    problems = []
    for n, (_, out, wrong) in enumerate(blocks, 1):
        if out:
            wrong = [*wrong, (None, "a new question has no out line")]
        problems += [f"question {n}{f' line {at}' if at else ''}: {reason}" for at, reason in wrong]
    return [texts for texts, _, _ in blocks], problems


def render(texts):
    """The content of a question file."""
    lines = [f"question: {texts.question}", f"answer: {texts.answer}"]
    lines += [f"wrong: {option}" for option in texts.wrong]
    lines += [f"why: {texts.why}"]
    lines += [f"source: {name} | {link}" for name, link in texts.sources]
    return "".join(f"{line}\n" for line in lines).encode()


# ---------------------------------------------------------------- git. On its command lines stand only fixed words, full
# names of refs and hashes that git gave; paths and texts go in on stdin.


def call(root, *args, data=b"", env=None):
    """The ended git process. A missing login is an error at once, not a question."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    return subprocess.run(["git", *args], cwd=root, input=data, capture_output=True, env=env)


def reason(done):
    """The line in which git says why it failed."""
    lines = done.stderr.decode("utf-8", "replace").splitlines()
    found = [line for line in lines if "fatal:" in line or "error:" in line] or lines
    return one_line(found[0]) if found else f"exit code {done.returncode}"


def one_line(text):
    return "".join(ch if ch.isprintable() else " " for ch in text)


def git(root, *args, data=b"", env=None):
    """What git prints, as bytes."""
    done = call(root, *args, data=data, env=env)
    if done.returncode:
        raise Stop(f"git: {reason(done)}")
    return done.stdout


def refs(root):
    """{full name: commit} of the refs of this script."""
    lines = git(root, "for-each-ref", "--format=%(refname) %(objectname)", "refs/trivia/")
    return dict(line.split() for line in lines.decode().splitlines())


def point(root, ref, commit):
    git(root, "update-ref", ref, commit)


def tip(root):
    """The commit of the branch on the server, None when there is no such branch. Asked for a name, git also names tags
    and branches that only end in it."""
    for line in git(root, "ls-remote", "origin", BRANCH).splitlines():
        commit, _, name = line.partition(b"\t")
        if name == BRANCH.encode():
            return commit.decode()
    return None


def git_file(root, name):
    """The place of a file in git's own folder, which no search in the repository looks into."""
    return os.path.join(root, git(root, "rev-parse", "--git-path", name).decode().strip())


def cut(root, commit):
    """The history of a commit ends too early in this clone: it was made with a depth."""
    try:
        with open(git_file(root, "shallow"), "rb") as f:
            ends = f.read().split()
    except FileNotFoundError:
        return False
    return not set(ends).isdisjoint(git(root, "rev-list", "--max-parents=0", commit).split())


def fetch(root):
    """The newest commit of the branch, with its files and its whole history in the local git store."""
    if tip(root) is None:  # else git would take a tag of this name
        raise Stop("there is no branch questions")
    for more in ((), ("--unshallow",)):  # git refuses the second one in a clone that is whole
        args = ("--quiet", "--no-tags", "--no-recurse-submodules", *more)
        git(root, "fetch", *args, "origin", f"+{BRANCH}:{NEWEST}")
        newest = refs(root).get(NEWEST)
        if newest and not cut(root, newest):
            return newest
    raise Stop(
        "this clone has only a part of the history of questions, and git did not get the rest"
    )


@functools.lru_cache(maxsize=2)  # a commit never changes, and get often asks twice for the same
def survey(root, commit, limits):
    """`Found` of a commit. It never looks below the folder of a run, and what several of these folders share is named only
    once: a few small folder objects can stand for millions of paths."""
    top = entries(root, commit)
    questions = below(root, top, rules.ROOT.encode())
    foreign = {decoded(name): mode for name, (mode, _) in top.items()}
    if questions:
        del foreign[rules.ROOT]
    runs = {}
    for name, (mode, hashed) in questions.items():
        path = f"{rules.ROOT}/{decoded(name)}"
        foreign[path] = mode
        if mode == FOLDER and rules.known(f"{path}/{rules.OUT_FILE}"):
            runs[path] = hashed
    inside = {h: unpacked(data) for h, data in contents(root, set(runs.values())).items()}

    good, shared, first = {}, {}, {}
    for run, hashed in sorted(runs.items()):
        files = inside[hashed]
        if files:  # an empty folder is told by its own name
            del foreign[run]
        # Only names with the digits of the run, or out.txt, can be ours: they are told for each run. The others are told
        # for the first run that has this folder.
        digits = (rules.run_digits(run.rpartition("/")[2]) or "").encode()
        told = {name for name in files if digits in name or name == rules.OUT_FILE.encode()}
        if first.setdefault(hashed, run) == run:
            told = files
        elif len(told) < len(files):
            shared[f"{run}/"] = (len(files) - len(told), f"{first[hashed]}/")
        for name in told:
            path, there = f"{run}/{decoded(name)}", files[name]
            if there[0] in PLAIN and rules.known(path):
                good[path] = there
            else:
                foreign[path] = there[0]
    size = sizes(root, {hashed for _, hashed in good.values()})
    for path, (mode, hashed) in list(good.items()):
        if size[hashed] > limits.file:
            foreign[path] = mode
            del good[path]
    return Found(good, foreign, shared)


def others_in(found):
    """How many names in a commit are not those of good files. A foreign folder is one name."""
    return len(found.foreign) + sum(count for count, _ in found.shared.values())


def bankable(root, commit, limits):
    """({path: hash} of the good files of a commit, number of the other names)."""
    if not commit:
        return {}, 0
    found = survey(root, commit, limits)
    return {path: hashed for path, (_, hashed) in found.good.items()}, others_in(found)


def sizes(root, hashes):
    """{hash: bytes} of files in the local git store."""
    if not hashes:
        return {}
    data = "".join(f"{h}\n" for h in hashes).encode()
    lines = git(root, "cat-file", "--batch-check=%(objectname) %(objectsize)", data=data)
    return {h: int(size) for h, size in map(str.split, lines.decode().splitlines())}


def contents(root, hashes):
    """{hash: content} of files and folders in the local git store."""
    if not hashes:
        return {}
    out = git(root, "cat-file", "--batch", data="".join(f"{h}\n" for h in hashes).encode())
    found, at = {}, 0
    while at < len(out):
        start = out.index(b"\n", at) + 1
        hashed, _, size = out[at:start].decode().split()
        at = start + int(size) + 1
        found[hashed] = out[start : at - 1]
    return found


def blob(data):
    """git's hash of a file with this content."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def decoded(name):
    return name.decode("utf-8", "surrogateescape")


def unpacked(folder):
    """{name as bytes: (mode, hash)} from git's content of a folder. It can hold odd modes, like 100664: each counts as the
    one that git itself makes of it."""
    found, at = {}, 0
    while at < len(folder):
        end = folder.index(b"\0", at)
        mode, _, name = folder[at:end].partition(b" ")
        kind = int(mode, 8) >> 12
        if kind == 8:
            mode = PLAIN[int(mode, 8) >> 6 & 1]  # may the owner run it
        else:
            mode = {4: FOLDER, 10: LINK}.get(kind, SUBMODULE)
        at = end + 21
        found[name] = (mode, folder[end + 1 : at].hex())
    return found


def entries(root, tree):
    """`unpacked` of a folder, or of the top folder of a commit."""
    (folder,) = contents(root, [f"{tree}^{{tree}}"]).values()
    return unpacked(folder)


def below(root, folder, name):
    """`entries` of the folder `name` in `folder`, itself as `entries` gives it. None when something else has this name."""
    mode, hashed = folder.get(name, ("", ""))
    return entries(root, hashed) if mode == FOLDER else {}


def store(root, folders):
    """The hashes of new folders, each given as `entries` gives them."""
    lines = []
    for folder in folders:
        for name, (mode, hashed) in folder.items():
            kind = {FOLDER: "tree", SUBMODULE: "commit"}.get(mode, "blob")
            lines.append(f"{mode} {kind} {hashed}\t".encode() + name + b"\0")
        lines.append(b"\0")  # the end of this folder
    return git(root, "mktree", "-z", "--batch", data=b"".join(lines)).decode().split()


def commit_tree(root, parent, tree, message):
    """A new commit on top of `parent`, not pushed yet."""
    who = {"GIT_AUTHOR_NAME": AUTHOR, "GIT_AUTHOR_EMAIL": MAIL}
    who |= {"GIT_COMMITTER_NAME": AUTHOR, "GIT_COMMITTER_EMAIL": MAIL}
    args = ("--no-gpg-sign", tree, "-p", parent, "-F", "-")
    return git(root, "commit-tree", *args, data=message.encode(), env=who).decode().strip()


def send(root, parent, commit, moved):
    """Push a commit to the branch, never forced. The problem line, None when it is there; `moved`: the line for a branch
    that is no longer at `parent`."""
    point(root, OUTBOX, commit)
    args = ("--porcelain", "--no-follow-tags", "--no-recurse-submodules")
    done = call(root, "push", *args, "origin", TO_BRANCH)
    if done.returncode == 0:
        return None
    now = tip(root)
    if now == commit:  # it arrived, only the answer was lost
        return None
    if now != parent:
        return moved
    refused = [x for x in done.stdout.decode("utf-8", "replace").splitlines() if x[:1] == "!"]
    return f"questions cannot be pushed: {one_line(refused[0]) if refused else reason(done)}"


# ---------------------------------------------------------------- bank/ and the branch


def changes(files, old):
    """What was changed in bank/ by hand or by `add`: ({path: content, None for an out.txt taken away}, paths that are
    missing without a meaning). `files`: as `load` gives them, `old`: {path: hash} of the commit bank/ was made from.
    An out.txt was taken away when the questions of its folder are still there."""
    own = {p: data for p, data in files.items() if rules.known(p) and blob(data) != old.get(p)}
    missing = []
    for path in old.keys() - files.keys():
        beside = []
        if is_out(path):
            beside = [p for p in old if p.startswith(folder_of(path)) and p != path]
        if beside and all(p in files for p in beside):
            own[path] = None
        else:
            missing.append(path)
    return own, sorted(missing)


def is_out(path):
    return path.endswith(f"/{rules.OUT_FILE}")


def folder_of(path):
    """With the `/` at its end."""
    return path[: path.rindex("/") + 1]


def check_folders(root, folders):
    """Stops when one of these folders of bank/ is a link: a file written there would land elsewhere."""
    top = os.path.join(os.path.realpath(root), BANK)
    for folder in folders:
        full = os.path.normcase(os.path.join(top, *folder.split("/")[:-1]))
        if os.path.normcase(os.path.realpath(full)) != full:
            raise Stop(f"{BANK}/{folder} is a link or in one: move the link away, then get")


def settle(root, old, new, limits):
    """Bring bank/ from `old` to `new`, both {path: hash}. (own changes that stay as `changes` gives them, problem
    lines about files changed on both sides: there the new version stands)."""
    files, _ = load(os.path.join(root, BANK), limits)
    own, _ = changes(files, old)
    stay, todo, problems = {}, [], []
    for path in sorted({*old, *new, *own}, key=lambda p: (folder_of(p), not is_out(p), p)):
        before, after = old.get(path), new.get(path)
        if path in own:
            mine = None if own[path] is None else blob(own[path])
            if mine == after:
                continue
            if before == after:
                stay[path] = own[path]
                continue
            problems.append(f"changed on both sides, the branch's version stands: {path}")
        elif (before if path in files else None) == after:
            continue
        todo.append((path, after))
    # out.txt comes first in each folder: a run that is out is never there without it
    write(root, todo)
    return stay, problems


def write(root, todo):
    """Change files in bank/, in this order: (path, hash of the new content in the git store, None: the file goes)."""
    if not todo:
        return
    data = contents(root, {after for _, after in todo if after})
    check_folders(root, sorted({folder_of(path) for path, _ in todo}))
    half = git_file(root, f"trivia-new-{os.getpid()}")  # another run of this script has another one
    for path, after in todo:
        full = os.path.join(root, BANK, *path.split("/"))
        if after is None:
            os.remove(full)
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(half, "wb") as f:
            f.write(data[after])
        os.replace(half, full)  # so a stopped get leaves no half file


def ignore_bank(root):
    """Keep bank/ out of `git status` and `git add` in this clone."""
    file = git_file(root, "info/exclude")
    os.makedirs(os.path.dirname(file), exist_ok=True)
    with open(file, "a+b") as f:
        f.seek(0)
        there = f.read()
        if f"/{BANK}/".encode() not in there.splitlines():
            f.write((b"" if there[-1:] in (b"", b"\n") else b"\n") + f"/{BANK}/\n".encode())


def named(path, data):
    return path if data is not None else f"{path} (taken away)"


def get(root, limits):
    at = refs(root)
    if os.path.lexists(os.path.join(root, BANK)) and not at.keys() & {BANKED, NEXT}:
        return [f"{BANK}/ is of unknown origin: move it away, then get"]
    newest = fetch(root)
    ignore_bank(root)
    steps = [newest]
    going = at.get(NEXT)
    if going not in (None, at.get(BANKED), newest):
        # an earlier get was stopped, or the answer to a push was lost: what it wrote is no change made here
        if call(root, "merge-base", "--is-ancestor", going, newest).returncode == 0:
            steps = [going, newest]
    problems = []
    old, _ = bankable(root, at.get(BANKED), limits)
    for commit in steps:
        point(root, NEXT, commit)
        new, others = bankable(root, commit, limits)
        own, found = settle(root, old, new, limits)
        point(root, BANKED, commit)
        problems += found
        old = new
    # a branch without a question has written nothing
    os.makedirs(os.path.join(root, BANK), exist_ok=True)
    count = sum(not is_out(path) for path in old)
    print(f"{BANK}/ is at {newest}, {count} question files, {others} other names left out")
    for path in sorted(own):
        print(f"not pushed yet: {named(path, own[path])}")
    return problems


def drop(root, limits, path):
    """Take back one change that `get` named as not pushed yet. Deleting the file by hand is no way to do it: an out.txt that
    is missing beside its questions is a change too, it brings the run back."""
    commit = refs(root).get(BANKED)
    if commit is None:
        return [f"{BANK}/ is not complete: run get first"]
    old, _ = bankable(root, commit, limits)
    files, _ = load(os.path.join(root, BANK), limits)
    own, _ = changes(files, old)
    if path not in own:
        return [f"{rules.shown(path, limits)}: get names no change with this path"]
    write(root, [(path, old.get(path))])
    print(f"dropped: {named(path, own[path])}")
    return []


def push(root, limits, file):
    with open(file, "rb") as f:
        message = f.read().decode("utf-8-sig", "surrogateescape").strip()
    if not message or not message.isprintable():
        return [f"{file}: the commit message is not one line of text"]
    parent = refs(root).get(BANKED)
    if parent is None:
        return [f"{BANK}/ is not complete: run get first"]
    old, _ = bankable(root, parent, limits)
    files, problems = load(os.path.join(root, BANK), limits)
    own, missing = changes(files, old)
    for path in sorted(files):
        if not rules.known(path):
            problems.append(rules.told(path, limits, (None, "unknown file name, move it away")))
        elif len(files[path]) > limits.file:
            problems.append(f"{path}: the file has more than {limits.file} bytes")
    problems += [f"{path}: is missing in {BANK}/, run get first" for path in missing]
    if problems:
        return rules.few(problems, limits)
    if not own:
        print("nothing to push")
        return []

    moved = "the branch moved, nothing pushed: run get, all, push"
    now = tip(root)
    if now is None:
        return ["there is no branch questions"]
    if now != parent:
        return [moved]
    written = [path for path, data in own.items() if data is not None]
    names = "".join(f"{BANK}/{path}\n" for path in written).encode()
    args = ("-w", "--no-filters", "--stdin-paths")
    hashes = git(root, "hash-object", *args, data=names).decode().split()
    if hashes != [blob(own[path]) for path in written]:
        return [f"a file in {BANK}/ changed just now, nothing pushed: run push again"]

    top = entries(root, parent)
    questions = below(root, top, rules.ROOT.encode())
    folders = {}
    for path, data in own.items():
        _, folder, name = path.encode().split(b"/")
        if folder not in folders:
            folders[folder] = below(root, questions, folder)
        if data is None:
            del folders[folder][name]
        else:
            folders[folder][name] = (PLAIN[0], blob(data))
    for folder, hashed in zip(folders, store(root, folders.values()), strict=True):
        questions[folder] = (FOLDER, hashed)
    top[rules.ROOT.encode()] = (FOLDER, *store(root, [questions]))
    commit = commit_tree(root, parent, *store(root, [top]), message)
    point(root, NEXT, commit)
    problem = send(root, parent, commit, moved)
    if problem:
        return [problem]
    point(root, BANKED, commit)
    print(f"pushed {commit}")
    for path in sorted(own):
        print(named(path, own[path]))
    return []


def mark(path):
    """Behind a foreign name that stands in the place of something of ours, else ""."""
    if rules.known(path):
        return " | takes a run out" if is_out(path) else " | name of a question"
    if rules.known(f"{path}/{rules.OUT_FILE}"):
        return " | name of a run"
    return " | name of the folder of all questions" if path == rules.ROOT else ""


def clean(root, limits, commit=None):
    """Moves neither BANKED nor NEXT: only the next get can say what is a change made here."""
    newest = fetch(root)
    keep, foreign, shared = found = survey(root, newest, limits)
    count = others_in(found)
    moved = "the branch moved, nothing taken away: run clean again and look at the names again"
    if commit not in (None, newest):
        return [moved]
    if not count:
        print("nothing to take away")
        return []
    if commit is None:
        print(f"{count} names on the branch are no questions:")
        for path in sorted(foreign, key=lambda p: (not mark(p), p)):
            end = "/" if foreign[path] == FOLDER else ""
            print(rules.shown(path, limits) + end + mark(path))
        for folder, (more, first) in shared.items():
            print(f"{folder}: everything else in it ({more}) is also in {first}")
        print(f"to take them away: clean {newest}")
        return []

    # the server obeys an out.txt of any size: taken away, its run would come back
    large = [p for p in sorted(foreign) if rules.known(p) and is_out(p) and foreign[p] in PLAIN]
    if large:
        return [f"first write a right {path} into {BANK}/ and push it" for path in large]
    if all(map(is_out, keep)):
        put = f"first put the questions back into {BANK}/ and push them"
        return [f"no question would be left, nothing taken away: {put}"]
    folders = {}
    for path, there in keep.items():
        _, folder, name = path.encode().split(b"/")
        folders.setdefault(folder, {})[name] = there
    hashes = store(root, folders.values())
    questions = {name: (FOLDER, hashed) for name, hashed in zip(folders, hashes, strict=True)}
    top = {rules.ROOT.encode(): (FOLDER, *store(root, [questions]))}
    message = f"clean: {count} names that are no questions"
    new = commit_tree(root, newest, *store(root, [top]), message)
    problem = send(root, newest, new, moved)
    if problem:
        return [problem]
    print(f"taken away: {count}, the branch is at {new}: run get")
    return []


# ---------------------------------------------------------------- commands: problem lines, none when all is well


def summary(question):
    out = " | out" if question.state == rules.OUT else ""
    return f"{question.id} | {question.texts.question} | {question.texts.answer}{out}"


def overview(root, limits):
    questions, live, _ = judge(root, limits)
    print("active questions:")
    for group in rules.GROUPS:
        print(f"{group} {sum(q.group == group for q in live)}")
    newest = sorted((q for q in questions if q.texts is not None), key=rules.order, reverse=True)
    print("recent, the newest first, id | question | answer:")
    for question in newest[: limits.recent]:
        print(summary(question))
    return []


def like(root, limits, file):
    new, problems = given(file, limits, ("question", "answer"))
    if len(new) > limits.candidates:
        problems = [f"there are {len(new)} questions, at most {limits.candidates}"]
    if problems:
        return problems
    questions, _, _ = judge(root, limits)
    pairs = [(texts.question, texts.answer) for texts in new]
    for (question, answer), matches in zip(
        pairs, rules.similar(questions, pairs, limits), strict=True
    ):
        print(f"{question} | {answer}")
        for there, same in matches:
            print(f"  {summary(there)}{' | same question' if same else ''}")
        if not matches:
            print("  nothing like it")
    return []


def split(new, questions):
    """(texts to store, [(id, texts)] of those that are there already; a number instead of an id: the place in the texts to
    store). A new question is there when an active one, or an earlier new one, has its text, or one that is out has its
    text and its answer."""
    active, gone = {}, {}
    for there in sorted((q for q in questions if q.texts is not None), key=rules.order):
        text = rules.key(there.texts.question)
        if there.state == rules.ACTIVE:
            active.setdefault(text, there.id)
        else:
            gone[text, rules.key(there.texts.answer)] = there.id
    fresh, known = [], []
    for texts in new:
        text = rules.key(texts.question)
        there = active.get(text, gone.get((text, rules.key(texts.answer))))
        if there is None:
            there = len(fresh)
            fresh.append(texts)
        else:
            known.append((there, texts))
        active.setdefault(text, there)
    return fresh, known


def add(root, limits, folder, group, file):
    new, problems = given(file, limits)
    digits = rules.run_digits(folder)
    if digits is None:
        problems.append("the folder is not one of a run: YYYY-MM-DD-HHMM, or this with -extra")
    if group not in rules.GROUPS:
        problems.append(f"the group is not one of {', '.join(rules.GROUPS)}")
    if problems:
        return problems
    files, _ = load(root, limits)
    fresh, known = split(new, rules.read(files, limits).questions)

    here = f"{rules.ROOT}/{folder}"
    count = sum(p.startswith(f"{here}/") and p != f"{here}/{rules.OUT_FILE}" for p in files)
    if count + len(fresh) > limits.folder:
        return [f"the folder would have {count + len(fresh)} questions, at most {limits.folder}"]
    first = f"{group}-{digits}-"
    names = [path.rpartition("/")[2].removesuffix(".txt") for path in files]
    numbers = [name.removeprefix(first) for name in names if name.startswith(first)]
    last = max((int(n) for n in numbers if n.isascii() and n.isdigit()), default=0)
    ids = [f"{first}{n:02d}" for n in range(last + 1, last + 1 + len(fresh))]
    data = [render(texts) for texts in fresh]
    for texts, content in zip(fresh, data, strict=True):
        if len(content) > limits.file:
            problems.append(f"over {limits.file} bytes as a file: {texts.question}")
    if problems:
        return problems

    os.makedirs(os.path.join(root, rules.ROOT, folder), exist_ok=True)
    for qid, texts, content in zip(ids, fresh, data, strict=True):
        with open(os.path.join(root, rules.ROOT, folder, f"{qid}.txt"), "xb") as f:
            f.write(content)
        print(f"added {qid}: {texts.question}")
    for there, texts in known:
        name = ids[there] if isinstance(there, int) else there
        print(f"left out, same as {name}: {texts.question}")
    print(f"added {len(fresh)}, duplicates {len(known)}")
    return []


def check_all(root, limits):
    questions, live, problems = judge(root, limits)
    if not questions and not problems:
        problems = [f"there is no question in {rules.ROOT}/"]
    if not problems:
        print(f"no problem, {len(live)} active questions, {len(questions) - len(live)} out")
    return problems


# name: (function, how many words may follow it)
ON_BANK = {
    "overview": (overview, (0,)),
    "like": (like, (1,)),
    "add": (add, (3,)),
    "all": (check_all, (0,)),
}
ON_BRANCH = {
    "get": (get, (0,)),
    "drop": (drop, (1,)),
    "push": (push, (1,)),
    "clean": (clean, (0, 1)),
}


def run(limits, root, name, *args):
    """The problem lines of a command, None when there is no such command."""
    command, counts = {**ON_BANK, **ON_BRANCH}.get(name, (None, ()))
    if len(args) not in counts:
        return None
    bank = os.path.join(root, BANK)
    if name not in ("get", "clean") and not os.path.isdir(bank):
        return [f"there is no {BANK}/ here: run get first"]
    try:
        return command(bank if name in ON_BANK else root, limits, *args)
    except Stop as e:
        return [str(e)]
    except OSError as e:
        return [f"{e.filename or 'git'}: {e.strerror}"]


def main(argv, root="."):
    """`argv`: the command and what belongs to it. The exit code."""
    with open(os.path.join(os.path.dirname(__file__), "limits.json"), encoding="utf-8") as f:
        limits = rules.limits(json.load(f))
    problems = run(limits, root, *(argv or [""]))
    if problems is None:
        print(USAGE)
        return 1
    for line in problems:
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # Windows
    sys.exit(main(sys.argv[1:]))
