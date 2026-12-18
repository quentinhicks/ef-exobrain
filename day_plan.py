# A DAY'S PLAN, WRITTEN AS TEXT (2026-10-28, Quentin's design "Calendar
# Plan"; 2026-11-20, "Calendar To-dos" 9a). Pure: text in, blocks out, no db
# — storage.block_segments_for asks this and resolves names (area, location,
# colour) against the db, so every surface that draws a day draws the plan
# from that one answer.
#
#   12:40-2. COS333: A4
#     * Finish Q3 [2b1]
#     * ~~Submit on Gradescope~~ [2b2]
#   7:30-9. CWR201: Library
#     7:30-7:40. Walk to Firestone
#     7:40-9. Find book, read
#       7:40-8:15. Find book
#   6:15-6:45. Eat dinner @ Quad
#   3:45-6. @ STOKES.
#
# One line per block: a time range, an optional CATEGORY before a colon (the
# area it is filed under), then its title. `@ place` after a title names a
# location. An indented time line is a block NESTED in the one above, to any
# depth, and a parent stretches to cover its children. Anything else is
# reported as skipped, never guessed at.
#
# A `*` LINE IS A TASK (2026-11-20, Quentin's design "Calendar To-dos"): a
# real to-do item, on the nearest time line above it, carrying the item's id
# in hex at its end (`[2b1]`, 1-5 digits). storage._plan_sync mints the id
# and keeps the item, its placement and this text agreeing; nothing here
# touches the db. `* ~~words~~ [id]` is a task crossed out — done. A `*` line
# under a `!` gate is a task too, and also the gate's description: what the
# judge holds it to is frozen in the gate's ledger row (plan_gate) when its
# window opens, so the item changing afterwards changes nothing judged.
#
# A LINE THAT IS ONLY `@ PLACE.` IS A FRAME (2026-11-20, the same design): a
# place you have to be, drawn as an outline over that stretch of the day. It
# can stand anywhere in the plan; it is read as DAYTIME (from 07:00, not from
# the line before) and moves no later line's reading. It is not a block: it
# takes no hours. A `*` line under it is a task on it.
#
# CROSSED OUT (2026-10-29, Quentin's instruction): `~~ … ~~`, on one line or
# across several, crosses lines out. A crossed-out block draws nothing.
# Crossing out a block crosses out what is nested in it and its tasks. Struck
# words inside a line that is not crossed out are simply dropped from it. An
# unclosed `~~` is just text, as in markdown, so a half-typed one hides
# nothing.
#
# A GATE (2026-10-30, Quentin's instruction): `!` before the time,
# `!12-12:10 Photo of problems 1-4 written out`, makes the line a block AND a
# PHOTO GATE on that block — the block takes its hours like any other, and
# the gate, described by the block's name, is drawn as a gate's dot at the
# block's close. `!!` makes it STRICT (2026-12-17, Quentin's instruction):
# the photos must show the task DONE, not progress; no excuse passes it; and
# a failure is final at the close, with no hour to appeal. Strictness is
# part of the gate, so it freezes with it at the opening (the lock). The
# block's range is the window photos are sent in, and
# what Claude judges them against is the gate's task: the block's name, its
# `*` lines and the block it sits in. It is the money path: qr_judge
# commits, judges and charges it. The line LOCKS the moment its window opens
# (`locked_change`): until then it is text like any other.
#
# Times are 12-hour without am/pm, so each is read as the first reading at or
# after the line before it: 8:55 then 9:10 then 1 (13:00) then 3:30 (15:30).
# An hour over 12 is already 24-hour. Minutes from the date's midnight; a plan
# may run past it (end up to 2880), the day_block convention. A PLAN'S NIGHT
# IS ITS OWN (2026-12-03, Quentin's instruction: wrap past midnight): a line
# may also START after midnight — `11:30-12:30` then `12:30-1` then `1-2` —
# up to `NIGHT_END` (06:00 next morning, where the first line's reading
# starts); past that a line is the next day's and is skipped.

import re

LINE_RE = re.compile(r'^(\s*)(!{0,2})\s*(\d{1,2})(?::(\d{2}))?\s*[-–—]\s*(\d{1,2})(?::(\d{2}))?\.?\s*(.*)$')
TASK_RE = re.compile(r'^(\s*)[*•]\s+(.*)$')
TASK_ID_RE = re.compile(r'\s*\[([0-9a-fA-F]{1,5})\]\s*$')
STRUCK_TASK_RE = re.compile(r'^\s*[*•]\s+~~(.+?)~~\s*(?:\[[0-9a-fA-F]{1,5}\]\s*)?$')
TASK_PARTS_RE = re.compile(r'^(\s*[*•]\s+)(.*?)(\s*\[[0-9a-fA-F]{1,5}\]\s*)?$')
FRAME_RE = re.compile(r'^@\s*(.+?)\.?\s*$')
CAT_RE = re.compile(r'^([A-Za-z][\w&/+ -]{0,18}?):\s*(.*)$')
LOC_RE = re.compile(r'\s*@\s*(.+)$')
STRIKE_RE = re.compile(r'~~(.+?)~~', re.S)

# Where the first line's reading starts: 6 means "8" is the morning, "1" is
# the afternoon. A frame is read from 07:00 whatever stands before it.
FIRST_REF = 6 * 60
FRAME_REF = 7 * 60
NIGHT_END = 1440 + FIRST_REF


def _pick(h, m, after, strict):
    # 24 is midnight written as the end of the day (`23-24.`), never 0.
    if h == 24 and m == 0:
        return next((c for c in (1440, 2880) if (c > after if strict else c >= after)), 2880)
    if h > 23 or m > 59:
        return None
    base = (h if h > 12 else h % 12) * 60 + m
    # 0 is only ever midnight: this one, opening the plan, else the next.
    if h == 0:
        if not strict and after <= FIRST_REF:
            return base
        return base if base > after else base + 1440
    cands = [base] if h > 12 else [base, base + 720, base + 1440]
    for c in cands:
        if (c > after) if strict else (c >= after):
            return c
    return cands[-1]


def _span(m, ref):
    s = _pick(int(m.group(3)), int(m.group(4) or 0), ref, False)
    if s is None:
        return None
    e = _pick(int(m.group(5)), int(m.group(6) or 0), s, True)
    if e is None or e <= s or s >= NIGHT_END or e > 2880:
        return None
    return s, e


def _line(m, ref, n):
    span = _span(m, ref)
    if not span:
        return None
    cat, title, loc = split_label(m.group(7))
    return {'start': span[0], 'end': span[1], 'cat': cat, 'title': title, 'loc': loc,
            'notes': [], 'tasks': [], 'kids': [], 'struck': False, 'gate': bool(m.group(2)),
            'strict': m.group(2) == '!!',
            'line': n, 'indent': len(m.group(1).replace('\t', '  '))}


# A block's words after its time: `CATEGORY: title @ place`. THE ONE READING
# of them — a grouping's name (storage.block_group) is read here too, so a
# block staged beside the week has the category, title and place the same
# line has in a plan. join_label writes them back.
def split_label(rest):
    rest, cat, loc = (rest or '').strip(), '', ''
    cm = CAT_RE.match(rest)
    if cm:
        cat, rest = cm.group(1).strip(), cm.group(2)
    lm = LOC_RE.search(rest)
    if lm:
        loc, rest = lm.group(1).strip(), rest[:lm.start()]
    return cat, rest.strip(), loc


def join_label(cat, title, loc=''):
    words = f'{cat}: {title}'.strip() if cat else (title or '').strip()
    return f'{words} @ {loc}'.strip() if loc else words


def _frame(m, n):
    fm = FRAME_RE.match(m.group(7).strip())
    span = fm and not m.group(2) and _span(m, FRAME_REF)
    if not span:
        return None
    return {'start': span[0], 'end': span[1], 'label': fm.group(1).strip(), 'tasks': [],
            'notes': [], 'kids': [], 'struck': False, 'gate': False, 'frame': True,
            'line': n, 'indent': len(m.group(1).replace('\t', '  '))}


# A `*` line as a task: its words (the id and any strike marks off), its id,
# and whether it is crossed out — the whole line inside `~~`, or its words.
def _task(clean, whole, orig, n):
    if not (TASK_RE.match(orig) or TASK_RE.match(clean)):
        return None
    sm = STRUCK_TASK_RE.match(orig)
    cm = TASK_RE.match(clean)
    body = sm.group(1) if sm else (cm.group(2) if cm else '')
    idm = TASK_ID_RE.search(orig) or TASK_ID_RE.search(clean)
    return {'text': TASK_ID_RE.sub('', body).strip(), 'id': int(idm.group(1), 16) if idm else None,
            'struck': bool(whole or sm), 'line': n}


# Each line as (text without its strike marks, crossed out?, as written). A
# line is crossed out when everything on it lies inside a `~~ … ~~`; a line
# only partly struck keeps what is outside the marks.
def _lines(text):
    struck, marks = set(), set()
    for m in STRIKE_RE.finditer(text):
        struck.update(range(*m.span()))
        marks.update((m.start(), m.start() + 1, m.end() - 2, m.end() - 1))
    out, pos = [], 0
    for raw in text.split('\n'):
        cells = [(c, pos + j) for j, c in enumerate(raw)]
        pos += len(raw) + 1
        whole = any(c.strip() for c, _ in cells) and \
            all(i in struck or not c.strip() for c, i in cells)
        drop = marks if whole else struck
        out.append((''.join(c for c, i in cells if i not in drop), whole, raw))
    return out


def parse(text, stretch=True):
    items, frames, skipped = [], [], []
    ref = FIRST_REF
    last = None          # the block or frame a `*` line belongs to
    stack = []           # the blocks a deeper-indented line may nest in
    for n, (clean, struck, orig) in enumerate(_lines(text or ''), 1):
        if not clean.strip():
            continue
        task = (TASK_RE.match(orig) or (struck and TASK_RE.match(clean))) and _task(clean, struck, orig, n)
        if task and last is not None:
            if last['struck']:
                task['struck'] = True
            if task['text']:
                last['tasks'].append(task)
                if not task['struck']:
                    last['notes'].append(task['text'])
            continue
        m = LINE_RE.match(clean)
        fr = m and _frame(m, n)
        if fr:
            fr['struck'] = struck
            if not struck:
                frames.append(fr)
            last = fr
            continue
        ind = len(m.group(1).replace('\t', '  ')) if m else 0
        # The line it is read forward from: the one it follows at its own
        # depth, else the block it sits in, else the plan's last top line.
        prior = stack[-1][1]['start'] if m and ind and stack else ref
        while stack and stack[-1][0] >= ind:
            stack.pop()
        parent = stack[-1][1] if m and ind and stack else None
        it = m and _line(m, prior, n)
        if not it:
            if not struck:
                skipped.append({'n': n, 'text': clean.strip()[:60]})
            continue
        it['struck'] = struck or bool(parent and parent['struck'])
        if parent:
            it['cat'] = it['cat'] or parent['cat']
            parent['kids'].append(it)
        else:
            items.append(it)
            ref = it['start']
        stack.append((ind, it))
        last = it
    if stretch:
        for it in items:
            _stretch(it)
    return {'items': items, 'frames': frames, 'skipped': skipped}


# A parent stretches over the children it still draws; a crossed-out parent
# over all of them, since it clears all of their hours. Deepest first.
def _stretch(it):
    for k in it['kids']:
        _stretch(k)
    kids = [k for k in it['kids'] if it['struck'] or not k['struck']]
    if kids:
        it['start'] = min([it['start']] + [k['start'] for k in kids])
        it['end'] = max([it['end']] + [k['end'] for k in kids])


# What a block is called: its title, else its category, so `3:30-4:45 COS333:`
# reads COS333.
def label_of(it):
    return it['title'] or it['cat'] or 'Plan'


# Every block at every depth, each with the block it sits in.
def walk(items, parent=None):
    for it in items:
        yield it, parent
        yield from walk(it['kids'], it)


# ── THE TASKS, AS LINES (2026-11-20) ──
# Every `*` line, with what it is on (`owner`: a block or a frame) and its
# 0-based index in text.split('\n').
def tasks_of(text):
    P = parse(text)
    out = []
    for owner, _ in list(walk(P['items'])) + [(f, None) for f in P['frames']]:
        out.extend(dict(t, idx=t['line'] - 1, owner=owner) for t in owner['tasks'])
    return out, P


def hex_id(item_id):
    return format(int(item_id), 'x')


def task_line(indent, content, item_id, struck=False):
    words = f'~~{content}~~' if struck else content
    tag = f' [{hex_id(item_id)}]' if item_id is not None else ''
    return f"{' ' * indent}* {words}{tag}"


def with_id(line, item_id):
    return f'{line.rstrip()} [{hex_id(item_id)}]'


def strike_line(line):
    m = TASK_PARTS_RE.match(line)
    if not m or STRUCK_TASK_RE.match(line):
        return line
    return f'{m.group(1)}~~{m.group(2)}~~{m.group(3) or ""}'


def unstrike_line(line):
    m = TASK_PARTS_RE.match(line)
    if not m or not STRUCK_TASK_RE.match(line):
        return line
    body = m.group(2)
    if body.startswith('~~') and body.endswith('~~') and len(body) > 4:
        body = body[2:-2]
    return f'{m.group(1)}{body}{m.group(3) or ""}'


def rename_line(line, content):
    m = TASK_PARTS_RE.match(line)
    if not m:
        return line
    body = f'~~{content}~~' if STRUCK_TASK_RE.match(line) else content
    return f'{m.group(1)}{body}{m.group(3) or ""}'


# Where a new task on `owner` goes: under its last task, else under its line,
# one step further in than the line it is on.
def task_insert_at(lines, owner):
    after = owner['tasks'][-1]['line'] - 1 if owner['tasks'] else owner['line'] - 1
    return after, owner.get('indent', 0) + 2


# Every live gate line, nested ones included, keyed by its window (start, end)
# in minutes from the date's midnight — the key a gate is stored under, so two
# gates may not share a window. A crossed-out `!` line is no gate. Each comes
# with the text Claude judges against: the line, its open tasks and its
# block. `done=True` reads every task whatever its strike: what the LOCK
# compares, since crossing a task out is doing it, not changing the gate.
def gate_lines(text, done=False):
    out = {}
    for g, parent in walk(parse(text)['items']):
        if g['gate'] and not g['struck']:
            out[(g['start'], g['end'])] = {'title': label_of(g), 'task': _gate_task(g, parent, done),
                                           'strict': g['strict']}
    return out


def _gate_task(g, parent, done=False):
    named = lambda it: ': '.join(x for x in (it['cat'], it['title']) if x) or 'Plan'
    said = lambda it: [t['text'] for t in it['tasks']] if done else it['notes']
    lines = [named(g)] + ['- ' + n for n in said(g)]
    if parent:
        lines.append('Inside the block: ' + named(parent))
        lines += ['- ' + n for n in said(parent)]
    return '\n'.join(lines)


# THE LOCK: a gate line whose window has opened (start <= now_min, minutes
# from the date's midnight) may not be added, removed, crossed out, moved or
# reworded. Returns the first one a save would touch, or None. Comparing the
# PARSED lines, not the text, so editing any other line stays free — unless it
# changes how a locked line's times read, which moves that gate and is refused.
# A task under it may be crossed out (done) and its id written in; neither
# changes the gate, whose requirements its ledger row froze at the opening.
# `free` names the (start, end) gates this write may take out or put back
# whole: a gate moved to groupings, and that move's undo (2026-12-04,
# Quentin's instruction: any block, past ones too). Its ledger row is what is
# judged and drawn, so the line leaving changes neither.
def locked_change(old, new, now_min, free=()):
    before, after = gate_lines(old, done=True), gate_lines(new, done=True)
    for key in sorted(set(before) | set(after)):
        if key in free and (key not in before or key not in after):
            continue
        if key[0] <= now_min and before.get(key) != after.get(key):
            return (before.get(key) or after.get(key))['title']
    return None


# ── A BLOCK WRITTEN IN AND TAKEN OUT (2026-11-28, Quentin's instruction:
# "groupings should be the same datatype as a plan block") ──
# A grouping put down on a day is a line here, its to-dos `*` lines under
# it; taken back off, the line and its tasks leave. Times are read forward
# from the line before, so a line goes in START order, and any line whose
# reading would change is PINNED: its times rewritten in the form that reads
# the same anywhere (an hour past 12 is already 24-hour). The result is
# parsed again and refused (None) if any other block reads differently.

def clock(minute):
    h, m = divmod(minute % 1440, 60)
    return f'{h}:{m:02d}' if m else str(h)


def _readings(text):
    return [(it['line'], it['start'], it['end'], it['struck'])
            for it, _ in walk(parse(text, stretch=False)['items'])]


def _pin(lines, idx, start, end):
    m = LINE_RE.match(lines[idx])
    if not m:
        return False
    rest = m.group(7)
    lines[idx] = f'{m.group(1)}{m.group(2)}{clock(start)}-{clock(end)}. {rest}'.rstrip()
    return True


# Pin every line that reads differently from `want` ({line index: (start,
# end)}), until the text reads as wanted or nothing more can be pinned.
def _settle(lines, want):
    for _ in range(len(want) + 1):
        now = {ln - 1: (a, b) for ln, a, b, struck in _readings('\n'.join(lines)) if not struck}
        # Top down: a line is read forward from the ones above it.
        off = sorted(i for i, se in want.items() if now.get(i) != se)
        if not off:
            return lines
        i = off[0]
        if not _pin(lines, i, *want[i]):
            return None
    return None


# `gate`: written as a `!` line (a photo gate moved to groupings and put
# back), standing alone — a gate never nests under a category's header.
def insert_block(text, start, end, label, tasks, gate=False):
    lines = text.split('\n') if (text or '').strip() else []
    old = [r for r in _readings(text or '') if not r[3]]
    nest = not gate and _nest_under(text or '', start, end, label, tasks)
    if nest:
        lines, origin, want, at = nest
    else:
        tops = parse(text or '', stretch=False)['items']
        at = next((it['line'] - 1 for it in tops if it['start'] > start), len(lines))
        new = [f'{"!" * int(gate)}{clock(start)}-{clock(end)}. {label}'] + [task_line(2, *t) for t in tasks]
        origin = list(range(len(lines)))
        lines[at:at] = new
        origin[at:at] = [None] * len(new)
        want = {at: (start, end)}
    back = {o: i for i, o in enumerate(origin) if o is not None}
    for ln, a, b, _ in old:
        if ln - 1 in back:
            want.setdefault(back[ln - 1], (a, b))
    out = _settle(lines, want)
    return ('\n'.join(out), at + 1) if out is not None else (None, None)


# A line's times as written (`1-2.`), so a line that moves keeps its words.
def _times(m):
    return m.string[m.end(2):m.start(7)].strip()


# A BLOCK BESIDE ONE OF ITS OWN CATEGORY NESTS UNDER IT (2026-12-01,
# Quentin's instruction: "when I add a plan block contiguous with a plan
# block with the same header it subindents under that header"). The header
# is a top-level block of the same category whose hours touch or overlap
# the new one's, not a gate and not crossed out. One holding blocks (or
# with no title of its own) takes the new block among them in start order;
# a lone block becomes `CATEGORY:` over both, its tasks going with it. The
# header's range is written as the union, since a line nested in it is read
# forward from its start. Returns (lines, origin, want, the new line's
# index) or None: origin[i] is the old index line i came from (None for a
# line written here), want the readings this rewrite decides.
def _nest_under(text, start, end, label, tasks):
    cat, title, loc = split_label(label)
    if not cat or not title:
        return None
    tops = parse(text, stretch=True)['items']
    raw = parse(text, stretch=False)['items']
    for k, (nb, nb0) in enumerate(zip(tops, raw)):
        if nb['struck'] or nb['gate'] or nb['cat'].lower() != cat.lower():
            continue
        if nb['start'] > end or nb['end'] < start:
            continue
        lines = text.split('\n')
        origin = list(range(len(lines)))
        head = nb['line'] - 1
        stop = tops[k + 1]['line'] - 1 if k + 1 < len(tops) else len(lines)
        while stop > head + 1 and not lines[stop - 1].strip():
            stop -= 1
        pad = ' ' * (nb['kids'][0]['indent'] if nb['kids'] else nb['indent'] + 2)
        want = {}
        if nb['kids'] or not nb['title']:
            at = next((kd['line'] - 1 for kd in nb['kids'] if kd['start'] > start), stop)
        else:
            # The lone block steps in, under a header written in its place.
            m = LINE_RE.match(lines[head])
            tl = [t['line'] - 1 for t in nb['tasks']]
            kid = [f"{pad}{_times(m)} {join_label('', nb['title'], nb['loc'])}"] + ['  ' + lines[i] for i in tl]
            lines[head] = f"{m.group(1)}{clock(nb0['start'])}-{clock(nb0['end'])}. {nb['cat']}:"
            origin[head] = None
            for i in sorted(tl, reverse=True):
                del lines[i]
                del origin[i]
            first = start < nb0['start']
            lines[head + 1:head + 1] = kid
            origin[head + 1:head + 1] = [None] * len(kid)
            want[head + 1] = (nb0['start'], nb0['end'])
            at = head + 1 if first else head + 1 + len(kid)
        new = [f'{pad}{clock(start)}-{clock(end)}. {join_label("", title, loc)}'] + \
              [task_line(len(pad) + 2, *t) for t in tasks]
        lines[at:at] = new
        origin[at:at] = [None] * len(new)
        want = {(i + len(new) if i >= at else i): se for i, se in want.items()}
        want[at] = (start, end)
        span = (min(start, nb0['start']), max(end, nb0['end']))
        if span != (nb0['start'], nb0['end']) or origin[head] is None:
            want[head] = span
            origin[head] = None
        return lines, origin, want, at
    return None


# TYPED LINES NEST THE SAME WAY (2026-12-03, Quentin's instruction:
# `6-7. Recruiting: #1` then `7-8. Recruiting: #2` becomes `6-8.
# Recruiting:` over `6-7. #1` and `7-8. #2`). A top-level block beside one
# of its own category is taken out and put back in, so it lands where a
# block put down would (_nest_under), tasks and all. Only where one of the
# pair is NEW against `base` (the text the writer's field started from), so
# a plan nobody touched is not restructured; and only a line with a title of
# its own, so `7-8. Recruiting:` half-typed is left alone.
def nest_typed(text, base):
    key = lambda it: (it['start'], it['end'], full_label(it).lower())
    old = {key(it) for it in parse(base or '', stretch=False)['items']}
    loose = lambda it: not (it['struck'] or it['gate'])
    for _ in range((text or '').count('\n') + 1):
        tops, wide = parse(text, stretch=False)['items'], parse(text)['items']
        # The new line moves first; the old one only if the new one cannot
        # (taking a line out may leave the next unreadable, e.g. past 12).
        moves = sorted((b for b in tops if loose(b) and not b['kids'] and b['cat'] and b['title'] and any(
            a is not b and loose(a) and (a['title'] or a['kids'])
            and a['cat'].lower() == b['cat'].lower()
            and aw['start'] <= b['end'] and aw['end'] >= b['start']
            and not (key(a) in old and key(b) in old)
            for a, aw in zip(tops, wide))), key=lambda b: key(b) in old)
        for move in moves:
            rest, err = remove_block(text, move)
            out = rest and insert_block(rest, move['start'], move['end'], full_label(move),
                                        [(t['text'], t['id'], t['struck']) for t in move['tasks']])[0]
            if out and key(move) not in {key(it) for it in parse(out, stretch=False)['items']}:
                text = out
                break
        else:
            return text
    return text


# The block on `line` (1-based) — or, by `start` and `label`, the one an
# undo names — and its own tasks. A block holding blocks, a gate and a frame
# are not taken out: refused with the reason.
def find_block(text, line=None, start=None, label=None):
    for it, _ in walk(parse(text or '', stretch=False)['items']):
        if (line and it['line'] == line) or (line is None and it['start'] == start
                                             and full_label(it).lower() == (label or '').lower()):
            return it
    return None


# A block's words as written, place included — what a grouping keeps when
# the block leaves its plan, and how an undo finds it again.
def full_label(it):
    return join_label(it['cat'], it['title'], it['loc']) or label_of(it)


# ANOTHER DAY'S PLAN AS A START (2026-11-28, Quentin's instruction): its
# blocks and frames, and nothing that belonged to that day alone — no `*`
# task (each is a to-do item; copied, it would mint a twin or carry last
# week's id), nothing crossed out, and no `!` gate (a photo gate is money,
# and needs writing on purpose). Lines left out may change how the rest
# read forward, so any that would is pinned to the time it had.
def template(text):
    text = text or ''
    reads = _readings(text)
    want_at = {ln: (a, b) for ln, a, b, struck in reads if not struck}
    gone = {ln for ln, _, _, struck in reads if struck}
    keep, want = [], {}
    for n, (clean, whole, raw) in enumerate(_lines(text), 1):
        if whole or n in gone or TASK_RE.match(raw) or TASK_RE.match(clean):
            continue
        line = re.sub(r'^(\s*)!\s*', r'\1', clean.rstrip()) if LINE_RE.match(clean) else clean.rstrip()
        if not line.strip() and (not keep or not keep[-1].strip()):
            continue
        if n in want_at:
            want[len(keep)] = want_at[n]
        keep.append(line)
    while keep and not keep[-1].strip():
        keep.pop()
    out = _settle(keep, want)
    return '\n'.join(out if out is not None else keep)


# A PLAN BLOCK DROPPED ON A BLOCK OF ITS CATEGORY NESTS UNDER IT (2026-12-17,
# Quentin's instruction: "drop a block as an indentation to another block if
# they share the same heading" — the heading being the CATEGORY, his pick).
# Taken out (remove_block) and put back at the drop's start, its length and
# tasks kept, so _nest_under decides where it goes: one rule for a typed
# line, a grouping put down and a drop. A drop that would not nest is
# refused — a plan block's hours are moved by its line, not by a drag.
# Returns (text, the moved line, error).
def nest_block(text, it, start):
    if it['gate']:
        return None, None, 'A photo gate stands alone: it does not nest under a block.'
    rest, err = remove_block(text, it)
    if err:
        return None, None, err
    out, line = insert_block(rest, start, start + it['end'] - it['start'], full_label(it),
                             [(t['text'], t['id'], t['struck']) for t in it['tasks']])
    if out is None:
        return None, None, 'That time cannot be written into the plan without changing its other lines.'
    if not any(k['line'] == line and p for k, p in walk(parse(out, stretch=False)['items'])):
        return None, None, 'It shares no category with a block there, so it does not nest.'
    return out, line, None


def remove_block(text, it):
    if it['kids']:
        return None, 'It holds blocks of its own: take those out of the plan first.'
    # A photo gate comes out too (2026-12-03, Quentin's instruction), after
    # its window opens as well (2026-12-04): the door that floats it frees
    # it from the plan's lock (locked_change's `free`); its ledger row stays.
    lines = (text or '').split('\n')
    gone = {it['line'] - 1} | {t['line'] - 1 for t in it['tasks']}
    old = [r for r in _readings(text) if not r[3] and r[0] - 1 not in gone]
    keep = [l for i, l in enumerate(lines) if i not in gone]
    shift = lambda ln: ln - 1 - sum(1 for g in gone if g < ln - 1)
    want = {shift(ln): (a, b) for ln, a, b, _ in old}
    parent = next((p for k, p in walk(parse(text or '', stretch=False)['items']) if k['line'] == it['line']), None)
    if parent:
        keep, want = _fold(keep, want, parent, shift, it)
    out = _settle(keep, want)
    if out is None:
        return None, 'Taking it out would change how the lines after it read.'
    return '\n'.join(out), None


# THE REVERSE OF _nest_under (2026-12-01), so putting a block down and
# taking it up again leaves the plan as it was: a header whose range was
# written out to reach the block draws back to the blocks it still holds,
# and a bare header left holding one block folds back into it.
def _fold(keep, want, parent, shift, gone):
    kids = [k for k in parent['kids'] if k['line'] != gone['line'] and not k['struck']]
    if not kids:
        return keep, want
    head = shift(parent['line'])
    a, b = parent['start'], parent['end']
    if a == gone['start']:
        a = max(a, min(k['start'] for k in kids))
    if b == gone['end']:
        b = min(b, max(k['end'] for k in kids))
    want[head] = (a, b)
    bare = not (parent['title'] or parent['loc'] or parent['tasks'] or parent['gate'])
    if not bare or len(kids) > 1 or kids[0]['kids'] or len(parent['kids']) != 2:
        return keep, want
    kid = kids[0]
    at = shift(kid['line'])
    m = LINE_RE.match(keep[head])
    keep[head] = f"{m.group(1)}{_times(LINE_RE.match(keep[at]))} {join_label(parent['cat'], kid['title'], kid['loc'])}"
    cut = kid['indent'] - parent['indent']
    for t in kid['tasks']:
        i = shift(t['line'])
        if not keep[i][:cut].strip():
            keep[i] = keep[i][cut:]
    del keep[at]
    want = {(i - 1 if i > at else i): se for i, se in want.items() if i != at}
    want[head] = (kid['start'], kid['end'])
    return keep, want
