# The QR judge. Was a Cloudflare Worker cron (2026-08-08); now a systemd timer
# on the same box as the database, so it reads scans directly instead of over
# an authenticated HTTP hop.
#
# JUDGMENT IS PRESENCE-ONLY: a window is judged the moment it closes, and the
# test is a satisfying scan (geofence-passing where a geofence is set). The
# retired to-do gate is gone, and so is the routine gate (2026-10-05) — a QR URL
# is location proof.
#
# CHARGING IS NOT PORTED. The Worker's money path was disabled at five layers
# and re-enabling it is a deliberate, staged protocol (QR-accountability/
# RE-ENABLE.md). Bringing it across as dead code would have quietly recreated
# the thing that took money unexpectedly. Failures are still recorded in
# qr_charge_log with charge_status='would_fire', so the app's ✓/✗ colouring is
# unchanged — only the money is gone.
#
# qr_charge_log is a FAILURE log: no row is written when a window is satisfied,
# and outcomes() recomputes success from the scans instead. See the note in
# judge() — this is deliberate, not an omission.
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date as date_cls, datetime, timedelta

import day_plan
import storage
import schedule

# The process runs in the app's timezone — but only because __main__ calls
# storage.apply_timezone() itself. It does NOT inherit it: this is a separate
# process on a systemd timer, and for its whole life this comment claimed
# otherwise while the process actually ran under the OS zone. That zone is
# load-bearing here (mktime → UTC scan bounds, which day is "yesterday", when
# a 24h pending lands), and it decides real charges.
DOW = '0123456'  # 0 = Monday .. 6 = Sunday, matching recurring_task.days_of_week


def _dow_of(ymd):
    return str(datetime.strptime(ymd, '%Y-%m-%d').weekday())


def _date_plus(ymd, days):
    return (datetime.strptime(ymd, '%Y-%m-%d').date() + timedelta(days=days)).isoformat()


# THE DAY A WINDOW CLOSES ON. One spelling: this was `if offset` in one place
# and `offset == 1` in three others, which agree only while the offset is
# exactly 0 or 1 — and window_end_offset_days is an INTEGER column. The client
# had a third spelling (`off ? 1440 : 0`). A window's close date is not a
# question three functions should each answer.
def close_date_of(ymd, offset):
    return _date_plus(ymd, int(offset or 0))


def haversine_m(lat1, lng1, lat2, lng2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def weekly_window_for(node, ymd):
    raw = node.get('weekly_windows')
    if not raw:
        return None
    try:
        weekly = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return weekly.get(_dow_of(ymd)) or None


def source_window_for(node, ymd, resolve=None):
    """The gate's window for a date, taken from its SCHEDULE SOURCE (2026-08-11).

    A gate is judged once per date — `qr_scan` and `qr_charge_log` are both
    UNIQUE(node_id, date) — so a source yielding two intervals on one day
    contributes the first one that STARTS that day. That last part is the whole
    subtlety: day_intervals clips at both edges, so a 23:00→07:00 gate appears on
    every date twice, as last night's tail (00:00–07:00) and tonight's head
    (23:00–24:00). Taking the earliest would judge the tail and silently turn a
    sleep gate into a 7-hour morning window.
    """
    occ = _starting_occurrence(node, ymd, resolve)
    if not occ:
        return None
    start, end = occ
    return (start.strftime('%H:%M'), end.strftime('%H:%M'),
            (end.date() - start.date()).days)


def _starting_occurrence(node, ymd, resolve=None):
    """The occurrence that STARTS on `ymd`, unclipped.

    Deliberately not day_intervals(): that clips to the day, so a 23:00→07:00
    window comes back as 23:00–24:00 and the gate would be judged as closing at
    midnight. A gate needs the real end and the day offset, which only the raw
    occurrence carries.
    """
    uid = node.get('source_uid')
    if not uid:
        return None
    if resolve is None:
        resolve, _ = storage.schedule_resolver()
    src = resolve(uid)
    if not src:
        return None
    day = date_cls.fromisoformat(ymd)
    try:
        occs = schedule.occurrences(src, resolve, day, day)
    except schedule.Cycle:
        return None
    return next(((s, e) for s, e in occs if s.date() == day), None)


def resolve_window(node, ymd, override=None):
    # date override > SOURCE > weekly window > node defaults. This ordering is
    # mirrored in the timeline, the engage day and the Gates panel; changing it
    # here without changing them makes the app disagree with the judge.
    #
    # The source sits above the legacy columns rather than replacing them: the
    # adoption is additive (storage._adopt_gate_schedules), so a gate whose
    # source is somehow missing still judges against the window it always had.
    # A SEALED day is judged against the window it was sealed with, so that
    # is the answer for it everywhere (see THE COMMITMENT, above judge()).
    sealed = storage.qr_sealed_window(node['id'], ymd)
    if sealed:
        return sealed
    if override is None:
        override = storage.qr_get_override(node['id'], ymd)
    if override:
        # A day override is a deliberate decision about THIS day, so it stands as
        # written.
        return (override['window_start'], override['window_end'],
                override.get('window_end_offset_days') or 0)
    from_source = source_window_for(node, ymd)
    if from_source:
        return from_source
    weekly = weekly_window_for(node, ymd)
    if weekly:
        return (weekly['window_start'], weekly['window_end'],
                weekly.get('window_end_offset_days') or 0)
    return (node['window_start'], node['window_end'],
            node.get('window_end_offset_days') or 0)


def _hhmm_min(hhmm):
    h, m = str(hhmm).split(':')
    return int(h) * 60 + int(m)


def applies_on(node, ymd, override=None):
    # THE DAY OFF WINS OVER EVERY SCHEDULE. A skip is a deliberate day-level
    # decision made on the day-level surface, so it is asked first and answered
    # here rather than at each of the four callers — this function is the ONE
    # place "does this gate run on this date" is answered, and the judge, the
    # outcomes, the drawn windows and the read-out all reach it. A skipped day
    # therefore lands 'n/a' by the same road a non-run weekday does: judged,
    # frozen, and never charged.
    #
    # `override` mirrors resolve_window's parameter exactly: outcomes() has the
    # whole range prefetched and must not go back to the db per day.
    # A SEALED day runs: it was committed when its window opened, and nothing
    # after that reaches it (THE COMMITMENT, above judge()).
    if storage.qr_sealed_window(node['id'], ymd):
        return True
    if override is None:
        override = storage.qr_get_override(node['id'], ymd)
    if override and override.get('skipped'):
        return False
    # NOT BEFORE IT EXISTED (2026-11-05, Quentin's report: a gate made at 10:12
    # appeared on that morning's closed 07:30 window). A day whose window had
    # already opened when the gate was created was never a commitment — the
    # judge could not have sealed it, so it settles 'n/a' — and answering it
    # HERE is what keeps every drawing from showing it as a day the gate ran.
    if opened_before_created(node, ymd, override):
        return False
    # A RETIRED PROOF NEVER RUNS. Routine gates are gone (2026-10-05): nothing
    # runs a routine any more, so a row still saying 'routine' has nothing that
    # could clear it, and a gate nothing can clear is not a commitment, it is a
    # daily charge. The PATCH route refuses the mode; this is the lock on the
    # safe end for a row that somehow still carries it. Asked BEFORE the
    # schedule branches below, both of which RETURN. Lands 'n/a' by the same
    # road a non-run weekday does: judged, frozen, never charged.
    if is_retired_proof(node):
        return False
    # With a source, "does it run today" is whether the source has an occurrence
    # — days_of_week is only the fallback for a gate that has no source yet.
    # A gate RUNS on a date when its schedule has an occurrence STARTING that
    # date — not merely covering it, or a Monday 23:00 gate would also claim
    # Tuesday, which is the day its window happens to end on.
    if node.get('source_uid'):
        resolve, _ = storage.schedule_resolver()
        if resolve(node['source_uid']):
            return bool(_starting_occurrence(node, ymd, resolve))
    days = node.get('days_of_week')
    return days is None or _dow_of(ymd) in str(days)


def opened_before_created(node, ymd, override=None):
    # When the day's commitment would have begun: the window's opening, or
    # midnight for an all-day gate, whose commitment is the wall day. Compared
    # as datetimes, never as strings. A gate with no stamp predates the column.
    born = node.get('created_at')
    if not born:
        return False
    if is_all_day(node):
        opens = datetime.strptime(ymd, '%Y-%m-%d')
    else:
        opens = _local_dt(ymd, resolve_window(node, ymd, override)[0])
    return datetime.strptime(born[:19], '%Y-%m-%d %H:%M:%S') > opens


def _local_dt(ymd, hhmm):
    return datetime.strptime(ymd + ' ' + hhmm, '%Y-%m-%d %H:%M')


def _utc_iso(ymd, hhmm):
    # Window times are LOCAL wall clock; qr_scan.scanned_at is UTC with a Z
    # (the format the Worker wrote, kept so migrated rows and new ones compare
    # the same way). Converting here is load-bearing: comparing a naive local
    # bound against a UTC timestamp as strings silently misses every scan that
    # falls after local midnight in UTC — which for a 21:45 window is ALL of
    # them, so every night would have judged absent.
    #
    # mktime reads the tuple in the PROCESS timezone and handles DST, which is
    # the same convention the rest of the app dates things by.
    epoch = time.mktime(time.strptime(ymd + ' ' + hhmm, '%Y-%m-%d %H:%M'))
    return datetime.utcfromtimestamp(epoch).strftime('%Y-%m-%dT%H:%M:%S.000Z')


# ── ONE GATE, ONE PROOF, ONE VERDICT (2026-09-02, Quentin's instruction) ──
#
# This REPLACES the 50/50 split of 2026-08-22, which priced a scan and a linked
# routine as two halves of one stake. The split was itself a fix for an
# all-or-nothing rule that left a missed morning with no reason to do the
# routine at all — but it fixed that by coupling two commitments to one price,
# and coupling is what was actually wrong. Separated, nothing is ever
# pre-lost: each checkpoint keeps its own live incentive all day, and no
# checkpoint's failure discounts another's.
#
# So a gate is cleared by exactly ONE kind of proof, named in proof_mode:
#
#   'link' / 'tag'  a scan inside the window          (scan_satisfies)
#   'hours'         a number that meets the day's bar (hours_satisfies)
#
# 'routine' (its linked routine, finished) was the third until 2026-10-05,
# when routines became plain lists and nothing ran them any more. A row that
# still says it never runs — see is_retired_proof.
#
# THERE IS NO PARTIAL CREDIT ANY MORE. credit_pct is still written — 100 on a
# pass, 0 on a fail — and judged_outcome still reads the 50s frozen into rows
# judged under the split, because a judged day is frozen and history says what
# it said. Nothing can write a 50 again.


def day_verdict(node, ymd, scans, now=None, hours=None):
    """Did this gate's day pass? (ok, reason). THE one answer.

    `reason` is NULL on a pass — a row with no failure_reason is a judged
    success, which is what the freeze made a row mean (qr_reserve_judgment).
    """
    if is_hours_gate(node):
        # A number, not a scan.
        passed = (hours or hours_satisfies(node, ymd))[0]
        return (True, None) if passed else (False, 'hours_short')

    return ((True, None) if any(scan_satisfies(node, sc, ymd) for sc in scans)
            else (False, 'absent'))


def settle_after(node, ymd, window):
    """The moment this day can be judged without the answer still moving.

    A gate proved by a SCAN or by a NUMBER settles when its window closes:
    nothing about the day can change after that, which is what a window is.
    """
    if is_all_day(node):
        # The wall day ends, and with it the last minute that could have
        # cleared this gate: a scan or a number at 00:30 is a fact about the
        # new day, not the old one.
        return _local_dt(_date_plus(ymd, 1), '00:00')
    start, end, offset = window
    return _local_dt(close_date_of(ymd, offset), end)


# How far back a judge that has been down will reach. Bounded so a database
# restored from an old backup, or a gate created long ago, cannot walk a month.
BACKFILL_MAX_DAYS = 14


def _days_to_judge(node, today):
    # Always the normal two; further back only to the day after the last one
    # judged, so a running judge does exactly what it always did.
    yesterday = _date_plus(today, -1)
    last = storage.qr_last_judged_date(node['id'])
    first = _date_plus(today, -BACKFILL_MAX_DAYS)
    if last and last >= first:
        first = _date_plus(last, 1)
    older = []
    ymd = first
    while ymd < yesterday:
        older.append(ymd)
        ymd = _date_plus(ymd, 1)
    return older + [yesterday, today]


# ── THE COMMITMENT (2026-10-01, Quentin's instruction: simplify the money
# route so this stops happening) ──────────────────────────────────────────
#
# Every money bug before this had one shape: the judge decided AFTER a window
# closed what the day's commitment had been, by reading the settings as they
# were THEN — active, armed, run-days, window, skip, tag — so a change
# between the window and the judgment re-judged the past under the new value.
# Each was patched one setting at a time (n/a rows, row_revision, the skip
# store, armed_at, paused gates), and the next feature had to remember all of
# them, because a day with NO record was a candidate for a charge.
#
# The default is inverted. A day is at stake only if the judge SAW IT COMING:
#
#   1. Every tick before a window opens refreshes a provisional commitment —
#      the resolved window, the proof terms, and the stake if charging is
#      armed — or drops it if the gate is paused, off that day or called off.
#   2. The first tick after it opens SEALS that row, provided it was refreshed
#      within COMMIT_LEAD_MIN of the opening and the gate is still running.
#      The stake survives only if charging is still armed. Otherwise there is
#      no commitment for the day at all.
#   3. At settle the judge reads ONLY the sealed row and the proof. No sealed
#      row: 'n/a', never money. Money also needs charging armed at that moment
#      — turning it off is immediate.
#
# So nothing done after a window opens can reach that day: not resuming, not
# arming, not editing, not the judge having been down. A sealed
# window is also what resolve_window and applies_on answer for that day, so
# the calendar and the read-outs show the window being judged.
COMMIT_LEAD_MIN = 15


def day_opens_at(node, ymd, window):
    # The moment a day stops being provisional. An all-day gate is the whole
    # wall day, so it opens at midnight.
    if is_all_day(node):
        return _local_dt(ymd, '00:00')
    return _local_dt(ymd, window[0])


# The node fields the verdict reads, stamped so a change after the seal
# (link -> tag is immediate; a target raised mid-day) cannot reach the day.
COMMIT_TERMS = ('proof_mode', 'all_day', 'target_minutes', 'geofence_lat')


def committed_node(node, commitment):
    return dict(node, **json.loads(commitment.get('terms') or '{}'))


def _commit(node, ymd, now, settings):
    c = storage.qr_get_commitment(node['id'], ymd)
    if c and c['sealed_at']:
        return
    if storage.qr_judgment_exists(node['id'], ymd):
        return
    runs = bool(node['active']) and applies_on(node, ymd)
    window = resolve_window(node, ymd)
    opens = day_opens_at(node, ymd, window)
    if now < opens:
        if runs:
            terms = json.dumps({k: node.get(k) for k in COMMIT_TERMS})
            stake = stake_cents(settings) if settings['live'] else None
            storage.qr_put_commitment(node['id'], ymd, window, terms, stake,
                                      now.isoformat(timespec='seconds'))
        else:
            storage.qr_drop_commitment(node['id'], ymd)
        return
    if not c:
        return
    seen = datetime.fromisoformat(c['checked_at'])
    if runs and seen >= opens - timedelta(minutes=COMMIT_LEAD_MIN):
        storage.qr_seal_commitment(node['id'], ymd, now.isoformat(timespec='seconds'),
                                   c['staked_cents'] if settings['live'] else None)
    else:
        storage.qr_drop_commitment(node['id'], ymd)


def _settle(node, ymd, now, today, lines):
    if storage.qr_judgment_exists(node['id'], ymd):
        return
    c = storage.qr_get_commitment(node['id'], ymd)
    if not (c and c['sealed_at']):
        # Nothing was committed: the gate was paused, off that day, called
        # off, charging could not see it coming — or the judge was down. Frozen
        # 'n/a' once the day can no longer be committed, which is the record
        # saying so, and never a charge.
        window = resolve_window(node, ymd)
        if now >= settle_after(node, ymd, window):
            storage.qr_drop_commitment(node['id'], ymd)
            storage.qr_reserve_judgment(node['id'], ymd, None, 'n/a', None, window=window)
        return

    term = committed_node(node, c)
    window = (c['window_start'], c['window_end'], c['offset_days'] or 0)
    if now < settle_after(term, ymd, window):
        return
    if is_retired_proof(term):
        # Sealed under a proof that no longer exists (a routine gate sealed
        # before 2026-10-05): nothing can be asked of it, so the day is the
        # record of a gate that did not run — 'n/a', never money.
        storage.qr_reserve_judgment(node['id'], ymd, None, 'n/a', None, window=window)
        return
    open_iso, close_iso = day_scan_bounds(term, ymd, window)
    scans = storage.qr_scans_in_window(node['id'], open_iso, close_iso)
    # The bucket is a running total, so it is resolved ONCE and stamped: a
    # correction to last Tuesday must not rewrite what Wednesday was owed.
    hrs = hours_satisfies(term, ymd) if is_hours_gate(term) else None
    stamp = (hrs[2], hrs[1], hrs[3]) if hrs else None
    _ok, reason = day_verdict(term, ymd, scans, now, hours=hrs)
    if reason is None:
        storage.qr_reserve_judgment(node['id'], ymd, None, 'ok', None, window=window,
                                    credit_pct=100, hours=stamp)
        return
    if ymd < _date_plus(today, -1):
        # A judge that was down past the day after: judged and frozen, never
        # charged. Only yesterday and today may touch money.
        if storage.qr_reserve_judgment(node['id'], ymd, reason, 'stale', None,
                                       window=window, credit_pct=0, hours=stamp):
            lines.append('X   %s (%s): %s -> stale' % (node['label'], ymd, reason))
        return
    status = charge_for_failure(term, ymd, reason, c['staked_cents'],
                                window=window, hours=stamp)
    if status is not None:
        lines.append('X   %s (%s): %s -> %s' % (node['label'], ymd, reason, status))


def judge(now=None, verbose=False):
    now = now or datetime.now()
    today = now.date().isoformat()
    lines = []

    applied = storage.qr_apply_due_pending_changes(now.isoformat())
    for a in applied:
        lines.append('applied pending %s on node %s' % (a['field'], a['node_id']))

    settings = charge_settings()
    for node in storage.qr_get_nodes():
        # Yesterday too: a +1d window opens on its date and may still be open
        # after midnight. Tomorrow so a window opening just past midnight has
        # its provisional row from the ticks before it.
        for ymd in (_date_plus(today, -1), today, _date_plus(today, 1)):
            _commit(node, ymd, now, settings)
        for ymd in _days_to_judge(node, today):
            _settle(node, ymd, now, today, lines)
    plan_judge(now, settings, lines)

    if verbose:
        for line in lines:
            print(line)
    return lines


def outcomes(from_date, to_date, now=None):
    # The ✓/✗ the app paints on QR hairlines. READ from the judgment where one
    # exists — the day was decided when it closed and does not get a second
    # opinion from a config that has moved since (2026-08-17). Only a closed
    # day the judge never reached is still derived from its scans, which is
    # what history written before the freeze is. Windows that have not closed
    # yet are omitted entirely — neutral, not failed, which is why an un-judged
    # QR renders plain.
    now = now or datetime.now()
    judged = {(j['node_id'], j['date']): j
              for j in storage.qr_judgments_between(from_date, to_date)}
    overrides = {(o['node_id'], o['date']): o
                 for o in storage.qr_overrides_between(from_date, to_date)}
    # A +1d window opening on to_date can close as late as the end of to+1.
    scans = storage.qr_scans_between(_utc_iso(from_date, '00:00'),
                                     _utc_iso(_date_plus(to_date, 2), '00:00'))
    by_node = {}
    for s in scans:
        by_node.setdefault(s['node_id'], []).append(s)

    out = []
    for node in storage.qr_get_nodes(active_only=True):
        ymd = from_date
        while ymd <= to_date:
            if not applies_on(node, ymd, overrides.get((node['id'], ymd))):
                ymd = _date_plus(ymd, 1)
                continue
            start, end, offset = resolve_window(
                node, ymd, overrides.get((node['id'], ymd)))
            open_iso, close_iso = day_scan_bounds(node, ymd, (start, end, offset))
            # WHEN the day stops moving, asked of the judge's own function
            # rather than re-derived from the window — an all-day gate closes
            # at midnight, and painting it as failed while it was still
            # winnable is the bug this avoids.
            settles = settle_after(node, ymd, (start, end, offset))
            j = judged.get((node['id'], ymd))
            if j and j['charge_status'] == 'n/a':
                # Frozen as "the gate did not run that day" — neutral, exactly
                # as an applies_on miss is, even if it would apply now.
                ymd = _date_plus(ymd, 1)
                continue
            if j:
                # A judged day is read back, never re-derived. Which of the
                # three it was comes from the AMOUNT against the stake: a half
                # charge is a half-met day, and calling that "failed" would
                # hide the half that was met — the thing the split exists to
                # make visible.
                out.append({'node_id': node['id'], 'date': ymd,
                            'outcome': judged_outcome(j)})
            elif now >= settles:
                # A closed day the judge never reached. An hours gate is asked
                # its own predicate here — the SAME function judge() uses, which
                # is the point of there being one. Deriving it from scans would
                # paint every such day failed, since an hours gate has no scans
                # at all.
                if is_hours_gate(node):
                    ok = hours_satisfies(node, ymd)[0]
                else:
                    ok = any(
                        open_iso <= s['scanned_at'] <= close_iso and scan_satisfies(node, s, ymd)
                        for s in by_node.get(node['id'], []))
                out.append({'node_id': node['id'], 'date': ymd,
                            'outcome': 'success' if ok else 'failed'})
            ymd = _date_plus(ymd, 1)
    return out


# ── The 24h gates ─────────────────────────────────────────────────────────
#
# The whole accountability system rests on not being able to weaken a
# commitment in the moment you want to dodge it. TIGHTENING applies at once;
# LOOSENING waits 24 hours, by which time the window you were avoiding has
# passed. Ported verbatim from the Worker — these predicates ARE the teeth.

LOOSEN_DELAY_H = 24


def judged_outcome(judgment):
    """success / partial / failed, READ off a judgment row, never re-derived.

    Asked in one place so the timeline, the day read-out and anything later
    cannot disagree about what a half-charged day was. credit_pct is NULL on
    rows written before the split — and those rows meant the whole stake, so a
    missing value is a plain failure, which is what they were.

    NO NEW ROW CAN BE PARTIAL (2026-09-02): the split is gone and credit_pct is
    now only 100 or 0. 'partial' is kept because the rows judged between
    2026-08-22 and then carry 50, a judged day is FROZEN, and re-scoring them
    as plain failures would rewrite what they cost. Do not delete this branch
    to tidy up a state nothing writes; it is history, not dead code.
    """
    if not judgment.get('failure_reason'):
        return 'success'
    return 'partial' if (judgment.get('credit_pct') or 0) > 0 else 'failed'


def scan_satisfies(node, scan, ymd):
    """Does this scan clear that gate? THE one answer, asked in two places.

    It was written twice — once in judge() and once in outcomes() — and the two
    copies agreed right up until a third kind of proof existed. They read this
    now, so the history the app draws and the day the judge charges for cannot
    disagree about what counted. It is scan_refusal asked as a yes/no, so the
    reason a surface prints and the verdict the judge charges on are one rule.
    """
    return scan_refusal(node, scan, ymd) is None


def scan_refusal(node, scan, ymd):
    """WHY this scan does not clear that gate on that day — None when it does.

    HARD ('tag') means a verified NTAG 424 DNA tap and nothing else: not a link,
    not a geofence, however honest either looks. That is the whole point of the
    hard mode — a link can be opened anywhere and a geofence is a claim made by
    software you control, while a tap needs the tag in your hand.

    SOFT ('link') keeps the old rule — the link, geofenced where a fence is set
    — and accepts a tap too, because a tap is strictly stronger evidence than
    the thing being asked for.

    The REASON exists because a bare "does not count" was the whole read-out
    (2026-11-17, Quentin's report): a verified tap of the Mon/Wed/Sat/Sun tag
    on a Tuesday, inside the window, charged $3, and nothing said the day
    wanted the other tag.
    """
    # A TAP COUNTS ONLY ON ITS TAG'S DAYS (2026-11-05, Quentin's instruction:
    # one Wake gate, a weekday tag and a weekend tag). `ymd` is the gate's DAY,
    # not the wall date of the tap, so a 00:30 tap on a 23:00 window is asked
    # about the night it belongs to.
    if scan.get('proof') == 'tag' and not tag_clears_on(scan.get('tag_days'), ymd):
        return 'tag_day'
    if (node.get('proof_mode') or 'link') == 'tag':
        return None if scan.get('proof') == 'tag' else 'needs_tag'
    if scan.get('proof') == 'tag':
        return None
    if node.get('geofence_lat') is None or scan.get('geofence_pass') == 1:
        return None
    return 'outside_fence'


DAY_NAMES = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')


def day_names(digits):
    return ', '.join(DAY_NAMES[int(d)] for d in digits)


def tags_clearing(node, ymd):
    # The names of the live tags that clear this gate on that day, asked of
    # tag_clears_on — what the read-out says must be tapped, and what a refused
    # tap is told to use instead.
    return [t['label'] or t['uid'] for t in storage.qr_tags_for_node(node['id'], active_only=True)
            if tag_clears_on(t.get('days_of_week'), ymd)]


def refusal_words(node, scan, ymd):
    """The sentence for a scan that does not count — None when it does.

    Written ONCE, here, so the tap page and the gate read-out say the same
    thing; each surface used to say only "does not count", which left the
    person holding the wrong tag to work out the rule from the settings.
    """
    why = scan_refusal(node, scan, ymd)
    if why == 'tag_day':
        day = DAY_NAMES[int(_dow_of(ymd))]
        other = tags_clearing(node, ymd)
        return '%s clears this gate only on %s — on a %s %s.' % (
            scan.get('tag_label') or 'This tag', day_names(scan.get('tag_days') or ''), day,
            ('it takes ' + ' or '.join(other)) if other else 'no live tag clears it')
    if why == 'needs_tag':
        return 'This gate takes a verified tag tap, and a link scan is not one.'
    if why == 'outside_fence':
        return 'It was outside the geofence, or carried no location.'
    return None


def _window_words(node, ymd, window):
    if is_all_day(node):
        return 'all of %s' % DAY_NAMES[int(_dow_of(ymd))]
    start, end, offset = window
    return "%s's %s–%s%s window" % (DAY_NAMES[int(_dow_of(ymd))], start, end,
                                    ' +%dd' % offset if offset else '')


def tap_standing(node, scan, now=None):
    """What a scan just logged did for this gate: (counts, sentence).

    The sentence completes "this tap …" (counts / does NOT count / is too
    late), so the page and the Last taps row can both put it after a name.

    THE answer the tap page gives (2026-11-17, Quentin's instruction: say,
    after I scan, whether it verified and cleared an active gate). Asked in
    the judge's own terms — the day whose window the scan landed in (a +1d
    window opened yesterday included), that day's sealed terms where it has
    them, and scan_refusal — so the page cannot promise a day _settle will
    then charge for.
    """
    now = now or datetime.now()
    today = now.date().isoformat()
    at = scan['scanned_at']
    for ymd in (_date_plus(today, -1), today):
        if not applies_on(node, ymd):
            continue
        window = resolve_window(node, ymd)
        c = storage.qr_get_commitment(node['id'], ymd)
        term = committed_node(node, c) if c and c.get('sealed_at') else node
        open_iso, close_iso = day_scan_bounds(term, ymd, window)
        if not open_iso <= at <= close_iso:
            continue
        why = refusal_words(term, scan, ymd)
        if why:
            return False, 'does NOT count. ' + why
        return True, 'counts — %s is met.' % _window_words(term, ymd, window)
    if not applies_on(node, today):
        return False, 'does not count — the gate does not run today.'
    window = resolve_window(node, today)
    late = now >= settle_after(node, today, window)
    why = refusal_words(node, scan, today)
    return False, 'is %s — %s %s.%s' % (
        'too late' if late else 'too early', _window_words(node, today, window),
        'has closed' if late else 'has not opened', (' And ' + why) if why else '')


# ── Which days a tag clears ───────────────────────────────────────────────
#
# qr_gate_tag.days_of_week: the gate's weekday digits ('0' = Monday), NULL = every
# day. Stored SORTED and never as all seven — every day is NULL — so one set
# has one spelling and "did it change" is a string comparison.
ALL_DAYS = '0123456'


def norm_days(days):
    got = ''.join(sorted(set(str(days or '')) & set(ALL_DAYS)))
    return None if days is None or got == ALL_DAYS else got


def tag_clears_on(tag_days, ymd):
    return tag_days is None or _dow_of(ymd) in str(tag_days)


def tag_days_loosen(old, new):
    # More days is another way to clear the gate — an easing, 24h. Fewer is
    # tighter and lands at once.
    return bool(set(new or ALL_DAYS) - set(old or ALL_DAYS))


def uncovered_days(node, tags, keyed_uids):
    """The weekdays a TAG-ONLY gate runs on that no live, keyed tag clears.

    A gate nothing can clear is not a commitment, it is a daily charge — the
    rule that already refuses pausing or deleting the last tag, asked per day
    now that a tag may clear only some of them. "Runs on" is the schedule's
    next seven days, so a weekday the gate never runs is not owed a tag.
    """
    if (node.get('proof_mode') or 'link') != 'tag':
        return []
    live = [t for t in tags if t.get('active') and str(t['uid']).upper() in keyed_uids]
    out = []
    today = date_cls.today()
    for i in range(7):
        ymd = (today + timedelta(days=i)).isoformat()
        runs = (bool(_starting_occurrence(node, ymd)) if node.get('source_uid')
                else _dow_of(ymd) in str(node.get('days_of_week') or ALL_DAYS))
        if runs and not any(tag_clears_on(t.get('days_of_week'), ymd) for t in live):
            out.append(_dow_of(ymd))
    return sorted(out)


# ── The hours gate (2026-09-02, Quentin's design) ────────────────────────
#
# A THIRD kind of proof, and scan_satisfies' own docstring predicted it: the
# answer was written twice and the copies agreed right up until a third kind
# existed. So this is one function with the same two callers — judge() and
# outcomes() — and nothing anywhere re-derives it.
#
# The commitment is an average, not a day: T minutes a day, with a BUCKET of
# credit carried forward, so a long Saturday genuinely buys down Sunday.
#
#     R  = T - B                      what today owes
#     pass (H >= R):  B' = B + H - T
#     fail (H <  R):  B' = B + H // 2   and the stake is charged
#
# Two properties worth naming, because both are deliberate and neither is
# obvious. A failed day still banks half of what was worked, so B never falls
# on a miss and tomorrow's bar is never RAISED by failing — money settles a bad
# day, not carried debt, which is what stops the unpayable spiral every
# cumulative system dies of. And the bucket needs no cap, because a pass always
# subtracts the full T: an overworked bucket drains at T a day on its own.
#
# INTEGER MINUTES throughout. 2400/7 = 342.857... has no exact float and
# `H >= R` is a money decision made exactly at that boundary.
DEFAULT_TARGET_MINUTES = 343          # 2400 a week / 7 = 5h43m


def target_minutes(node):
    v = node.get('target_minutes')
    # NULL means the default, never zero — the charge_cents rule. A gate whose
    # target read as 0 would pass every day forever without saying so.
    return int(v) if v not in (None, '') else DEFAULT_TARGET_MINUTES


def hours_satisfies(node, ymd, bucket_in=None):
    """Did this day meet its requirement? (passed, logged, required, bucket_after).

    All four in integer minutes. `bucket_in` is read from the last judged day
    that carried one unless a caller already has it — never recomputed by
    walking the history, because the whole point of stamping it is that a later
    correction cannot reach back through it.
    """
    t = target_minutes(node)
    b = storage.qr_bucket_before(node['id'], ymd) if bucket_in is None else bucket_in
    req = t - b
    logged = storage.study_entry_minutes(node['id'], ymd)
    passed = logged >= req
    # Floor on the failed half: the bucket never overstates the credit it holds.
    after = (b + logged - t) if passed else (b + logged // 2)
    return passed, logged, req, after


def is_hours_gate(node):
    return (node.get('proof_mode') or 'link') == 'hours'


# A PROOF THAT NO LONGER EXISTS (2026-10-05). 'routine' was cleared by a
# routine's run, and the runner is gone. The ONE answer, asked by applies_on
# (the gate never runs) and _settle (a day sealed under it lands 'n/a').
def is_retired_proof(node):
    return (node.get('proof_mode') or 'link') == 'routine'


# ── ALL DAY: the window stops judging (2026-09-03, Quentin's instruction) ──
#
# A morning routine has a time it is MEANT to happen at and a commitment that
# is really "today"; study hours are a number owed by the day and nothing about
# a clock. Both were being judged against a window that existed to place the
# pill. So this predicate is the ONE answer to "does this gate's window judge".
#
# What the window still does, on every gate: `applies_on` decides which DAYS
# from the schedule and the pill draws at the window. What it stops doing is
# deciding whether the day was met.
def is_all_day(node):
    return bool(node.get('all_day'))


def day_scan_bounds(node, ymd, window):
    """The UTC range a scan must land in to count for `ymd`. ONE answer.

    Asked in three places — judge(), outcomes() and the gate read-out — which
    is exactly the shape scan_satisfies was written in twice before it became
    one function. An all-day gate takes the whole LOCAL day; every other gate
    takes its resolved window, tail included.

    An all-day gate ignores `window_end_offset_days` deliberately: the offset
    exists to carry a window past midnight, and a gate with no deadline inside
    its day has nothing to carry. The day is the date the gate is filed under.
    """
    start, end, offset = window
    if is_all_day(node):
        return _utc_iso(ymd, '00:00'), _utc_iso(_date_plus(ymd, 1), '00:00')
    return _utc_iso(ymd, start), _utc_iso(close_date_of(ymd, offset), end)


def is_loosening(field, current, nxt, node=None):
    if field == 'source_uid':
        # A source has no fields to compare, so the question is asked of the
        # WINDOWS the judge would read off each (source_window_for, the one
        # reading), day by day over a fortnight: a day the old schedule ran
        # and the new one drops, or a window not inside the old one, eases.
        # That catches weekly→monthly, a moved anchor and an added end date,
        # none of which is a loosened field. A day ADDED is a tightening.
        resolve, _ = storage.schedule_resolver()
        if not resolve(current):
            return False                      # nothing in force to ease
        if not resolve(nxt):
            return True                       # losing the schedule entirely is looser
        today = date_cls.today()
        for i in range(EASING_HORIZON_DAYS):
            ymd = (today + timedelta(days=i)).isoformat()
            old = source_window_for({'source_uid': current}, ymd, resolve)
            if not old:
                continue
            new = source_window_for({'source_uid': nxt}, ymd, resolve)
            if not new or not window_within(new, old):
                return True
        return False
    if field == 'target_minutes':
        # LOWERING the daily target is loosening — it is the requirement
        # itself. Raising it is immediate: nothing about the delay exists to
        # stop you committing harder. A blank resolves to the DEFAULT first,
        # because that is what will actually be judged, exactly as clearing a
        # stake does.
        cur = target_minutes({'target_minutes': current})
        new = target_minutes({'target_minutes': nxt})
        return new < cur
    if field == 'charge_cents':
        # LOWERING the stake is loosening, so it waits 24h like every other
        # way of making a gate easier. Raising it is immediate: nothing about
        # the delay exists to protect you from committing harder. Clearing it
        # back to the default counts as whichever direction that move is.
        # A blank resolves to the DEFAULT, because that is what will actually
        # be charged — comparing the raw values would let clearing a $9 stake
        # down to a $2 default through immediately, which is the loophole.
        default = charge_settings()['default_cents']
        cur = int(current) if current not in (None, '') else default
        new = int(nxt) if nxt not in (None, '') else default
        return new < cur
    if field in WINDOW_FIELDS:
        # A WINDOW IS TIGHTER WHEN IT LIES INSIDE THE OLD ONE (window_within):
        # an earlier deadline or a later opening. One field is read against
        # the rest of the window as the node holds it; schedule_node_patch
        # asks the whole window at once when a patch moves several.
        base = dict(zip(WINDOW_FIELDS, node_window(node or {})))
        return not window_within(node_window(dict(base, **{field: nxt})),
                                 node_window(dict(base, **{field: current})))
    if field == 'geofence_radius_m':
        return (nxt or 0) > (current or 0)      # a wider fence is easier to satisfy
    if field == 'days_of_week':
        # Dropping any applied day is loosening; adding days is tightening.
        return any(d not in str(nxt) for d in str(current or ''))
    if field == 'weekly_windows':
        # Per-day windows: if ANY weekday's effective window loosens against
        # its current effective state, the whole change waits. Comparing the
        # merged view (weekly entry over node defaults) is what stops a day
        # being loosened by deleting its entry and falling back to a slacker
        # default.
        def parse(v):
            if not v:
                return {}
            try:
                return json.loads(v)
            except (ValueError, TypeError):
                return {}
        cur, new = parse(current), parse(nxt)
        base = {'window_start': node['window_start'], 'window_end': node['window_end'],
                'window_end_offset_days': node.get('window_end_offset_days') or 0}
        for d in range(7):
            c = dict(base, **(cur.get(str(d)) or {}))
            n = dict(base, **(new.get(str(d)) or {}))
            if not window_within(node_window(n), node_window(c)):
                return True
        return False
    if field == 'all_day':
        # Turning the window off is the loosest thing a gate can be told short
        # of being deleted: a 06:00 deadline becomes "sometime today". It
        # waits 24h. Putting the window back in charge is a tightening and
        # applies at once, cancelling any queued easing, like every other
        # field.
        return not _falsy(nxt) and _falsy(current)
    if field == 'active':
        # Switching a gate OFF is the purest loosening there is. The dedicated
        # /disable route always queued it 24h; this predicate had no branch for
        # it, so the generic PATCH {'active': false} went through at once —
        # 20:55, five minutes before a 21:00 deadline, and tonight is not
        # judged. Turning one back ON is tightening and applies immediately.
        return _falsy(nxt) and not _falsy(current)
    if field == 'proof_mode':
        # ONE provable tightening, and everything else waits (2026-09-02).
        # link -> tag is the only
        # move that unambiguously demands MORE: the gate stops accepting a URL
        # you can open from bed and starts needing the object in your hand. It
        # applies at once, but only where a live tag exists to clear it with,
        # which app.py refuses at the door rather than pending.
        #
        # Every other move swaps one kind of proof for a DIFFERENT kind, and
        # there is no scale on which a scan and a number can be compared — so
        # none of them is proven tighter, and the allowlist rule says they
        # wait. This branch used to read `current == 'tag'`, which was
        # blacklist-shaped: link -> hours fell through as a tightening and
        # applied instantly on the money path. (Moving TO 'routine' is refused
        # at the door since 2026-10-05; moving off it waits like any swap.)
        return not (str(current) != 'tag' and str(nxt) == 'tag')
    if field in ('geofence_lat', 'geofence_lng'):
        # A fence cannot be proven tighter by comparing coordinates: moving it
        # is loosening for the place you were meant to be, and CLEARING it
        # makes any scan anywhere satisfy the gate. Adding one where there was
        # none is the only direction that is unambiguously tightening.
        if current in (None, ''):
            return False
        return str(nxt) != str(current)
    # NO PREDICATE MEANS NOT PROVEN TIGHTER. The fallthrough used to be False,
    # which made this an opt-in blacklist: any field nobody had thought about
    # applied instantly on the money path. It is an allowlist now — a new
    # QR_NODE_FIELDS entry waits 24h until someone writes its branch.
    return True


def _falsy(v):
    # '0' is a true string in Python, and these values arrive from JSON and
    # from the pending store as both types. ONE definition, in storage, because
    # the future-day projection (storage.row_as_of's callers) has to read a
    # queued `active` exactly the way the judge does.
    return storage.falsy(v)


def override_locked(node, ymd, now=None):
    # A day's deadline locks once its effective close is within 24h: the
    # override can no longer be created, moved OR removed. Removal is included
    # on purpose — deleting an override that made a day harder would otherwise
    # be a loophole straight back to the slacker default.
    now = now or datetime.now()
    start, end, offset = resolve_window(node, ymd)
    close_date = close_date_of(ymd, offset)
    return _local_dt(close_date, end) <= now + timedelta(hours=LOOSEN_DELAY_H)


# WITHIN THE LOCK, A DAY MAY STILL BE TIGHTENED (2026-10-08, Quentin's
# instruction: "allow me to tighten gates but not loosen them within 24
# hours"). The lock exists to stop a day being made EASIER as it comes due;
# it refused every change, so moving tonight's deadline earlier was refused
# exactly like moving it later. `window` is (start HH:MM, end HH:MM, end
# offset days).
def window_tightens(node, ymd, window):
    return window_within(window, resolve_window(node, ymd))


# ONE ANSWER TO "IS THIS WINDOW TIGHTER" (2026-12-07, Quentin's instruction:
# "I can move deadlines down but not up" — consistently). A scan counts only
# inside the window (day_scan_bounds), so a window is a tightening exactly
# when it lies inside the one it replaces: an earlier deadline or a later
# opening, and no scan it accepts was refused before. A later deadline, an
# earlier opening and a translation either way accept scans the old one
# refused, so they ease. Asked by the day lock (window_tightens), by every
# standing window field (is_loosening, weekly_windows) and by a schedule
# change (source_uid) — the standing half used to read it the other way
# round, as covered minutes, so a later deadline applied at once and an
# earlier one waited 24h. Windows are (start, end, offset days), in minutes.
WINDOW_FIELDS = ('window_start', 'window_end', 'window_end_offset_days')
EASING_HORIZON_DAYS = 14      # enough to see a fortnightly rule's phase


def node_window(row):
    if isinstance(row, (tuple, list)):
        return tuple(row)
    return (row.get('window_start'), row.get('window_end'),
            row.get('window_end_offset_days') or 0)


def window_within(window, outer):
    try:
        ns, ne = _window_span(window)
        cs, ce = _window_span(outer)
    except (TypeError, ValueError, AttributeError):
        return False                          # unreadable is not proven tighter
    return cs <= ns <= ne <= ce


def _window_span(w):
    return _hhmm_min(w[0]), _hhmm_min(w[1]) + int(w[2] or 0) * 1440


# The only fields a change to cannot make the gate easier to satisfy. Anything
# not named here has to be PROVEN tighter by is_loosening to apply at once.
QR_IMMEDIATE_FIELDS = ('label',)


# A CHANGE CAN BE DATED FORWARD (2026-08-17), and this is the one place that
# decides WHEN one lands. Two floors, and the later of them wins:
#
#   the easing floor — now for a tightening, now + 24h for a loosening. This
#   is the teeth above, and a date cannot get underneath it: asking for a
#   loosening "from tomorrow" when tomorrow is eight hours away still waits
#   the full 24h, and the caller is told the day it really starts.
#
#   the date you asked for — local midnight of it. A change dated forward is
#   NOT applied now even when it tightens: "7am from Wednesday" must leave
#   Tuesday alone, and tightening early would be a change nobody asked for.
#
# Returns (immediate {field: value}, pending {field: {value, apply_at,
# effective_date}}). apply_at is when the ROW is rewritten; effective_date is
# the first day the change governs, and the two differ for a plain easing —
# see storage.effective_date_for.
def schedule_node_patch(node, fields, effective_from=None, now=None):
    now = now or datetime.now()
    want = None
    if effective_from:
        want = datetime.combine(date_cls.fromisoformat(effective_from),
                                datetime.min.time())
    immediate, pending = {}, {}
    # A patch moving several edges of the window is ONE window, asked once:
    # field by field, 22:00–01:00+1d → 22:00–23:30 reads as a later end
    # clock beside a shorter offset, and neither half alone is a window.
    moved = {f: v for f, v in fields.items() if f in WINDOW_FIELDS}
    window_eases = moved and not window_within(
        node_window(dict(zip(WINDOW_FIELDS, node_window(node)), **moved)), node_window(node))
    for field, value in fields.items():
        if field not in storage.QR_NODE_FIELDS:
            continue
        if field in WINDOW_FIELDS:
            eases = window_eases
        else:
            eases = (field not in QR_IMMEDIATE_FIELDS
                     and is_loosening(field, node.get(field), value, node))
        at = now + timedelta(hours=LOOSEN_DELAY_H) if eases else now
        if want and want > at:
            at = want
        if at <= now:
            immediate[field] = value
        else:
            pending[field] = {
                'value': value, 'apply_at': at.isoformat(),
                'effective_date': storage.effective_date_for(
                    at, _governs_min(node, fields, at))}
    return immediate, pending


def _governs_min(node, fields, at):
    """The minute of `at`'s day this gate starts deciding anything.

    Its window OPENING, so effective_date_for can tell a change that is already
    in force from one that arrived too late to be. Without this every pending
    rounded up to the next day whatever the hour, which told a change made a
    day and a half before a 06:00 gate that it governed from the day after the
    one it could plainly have governed.

    Conservative in both directions it can be: a window_start in the same patch
    is taken at its EARLIEST reading, so a gate being moved earlier is judged
    against the earlier opening and never claims a day it could not have
    governed. Anything unresolvable returns None, which is the old
    always-round-up answer — late, never wrong.
    """
    try:
        start, _, _ = resolve_window(node, at.date().isoformat())
        opens = _hhmm_min(start)
    except Exception:
        return None
    want = (fields or {}).get('window_start')
    if want:
        try:
            opens = min(opens, _hhmm_min(want))
        except Exception:
            pass
    return opens


def apply_node_patch(node, fields, now=None):
    # The undated split, in the shape the callers before dates were added
    # still read: (immediate, pending) as {field: value}. One classifier —
    # this delegates rather than deciding again.
    immediate, pending = schedule_node_patch(node, fields, None, now)
    return immediate, {f: p['value'] for f, p in pending.items()}

# ── Charging ─────────────────────────────────────────────────
#
# ONE SWITCH AND THE CREDENTIALS (2026-10-01, Quentin's instruction). Money
# moves only when all three hold:
#
#   1. gate_charging_armed_at is set — written only by the arm action of
#      PATCH /api/gates/billing, cleared by disarming. That is the switch.
#   2. beeminder_auth_token is in config.json
#   3. beeminder_user is in config.json
#
# There were six (a live '1', a dry-run flag, the token, the user, the arming
# stamp and a code constant), each added to close a hole the last had left,
# and the panel needed a paragraph to say which combination was in force. The
# commitment (above judge()) is what made the extras unnecessary: a day costs
# money only if it was sealed with a stake while armed AND is still armed when
# it settles, so no switch can reach a day it did not see coming.
#
# The token lives in CONFIG.JSON, never in the database: the db is dumped to
# backups and pushed off-box, and a bearer token that moves money does not
# belong in a backup set. The panel can verify it but not read it.
BEEMINDER_CHARGES_URL = 'https://www.beeminder.com/api/v1/charges.json'
BEEMINDER_ME_URL = 'https://www.beeminder.com/api/v1/users/me.json'


def _cfg():
    try:
        with open('config.json') as f:
            return json.load(f)
    except Exception:
        return {}


def charge_settings():
    # Defaults are the SAFE end of every axis: not armed, capped, cheapest.
    cfg = _cfg()
    st = storage.get_settings() or {}
    token = cfg.get('beeminder_auth_token') or ''
    user = cfg.get('beeminder_user') or ''
    armed_at = st.get('gate_charging_armed_at') or None
    return {
        'live': bool(armed_at and token and user),
        'armed_at': armed_at,
        'cap_cents': int(st.get('gate_weekly_cap_cents') or 2500),
        'default_cents': int(st.get('gate_charge_cents') or 200),
        # A fixed per-charge card fee the card provider takes on its own
        # (Privacy.com charges one per transaction). The STAKE stays the total
        # a failure costs; Beeminder is billed stake minus this, so the fee
        # never silently raises the price of failing above what was set.
        'fee_cents': int(st.get('gate_card_fee_cents') or 0),
        'streak': storage.gate_miss_streak(),
        'token': token,
        'user': user,
    }


# THE PRICE OF A MISS (2026-12-13, Quentin's instruction): every gate missed in
# a row adds one more stake to the next, and any gate met resets it — so the
# first miss costs the stake, the second twice it, the third three times.
# ONE price for every gate and photo gate; a gate's own charge_cents is
# dormant. Asked only where a day is COMMITTED (_commit, plan_commit), so the
# price is the streak as it stood when the window opened and is sealed with
# it: a miss judged after that raises the next window, never this one.
def stake_cents(settings):
    return int(settings['default_cents']) * (int(settings['streak']) + 1)


def beeminder_charge(settings, amount_cents, note, sender=None):
    """Returns (status, charge_id): succeeded, failed (NOTHING was sent) or unknown."""
    if not settings['token'] or not settings['user']:
        return 'failed', None            # nothing was sent
    dollars = '%.2f' % max(1.0, amount_cents / 100.0)   # their minimum is $1
    body = {'auth_token': settings['token'], 'user_id': settings['user'],
            'amount': dollars, 'note': note}
    send = sender or _http_post
    try:
        ok, data = send(BEEMINDER_CHARGES_URL, body)
    except Exception:
        # The request may have REACHED Beeminder and created the charge — only
        # the response was lost. 'unknown', never 'failed': a failed charge is
        # one the system may retry, and retrying one that went through is how
        # you get billed repeatedly. 'unknown' counts against the cap for the
        # same reason.
        return 'unknown', None
    if not ok:
        return 'failed', None
    return 'succeeded', _charge_id(data)


def _charge_id(data):
    # Beeminder returns Mongo extended JSON: id is {"$oid": "6a7b64..."}, not a
    # string. Storing the dict raised sqlite3.ProgrammingError inside
    # qr_settle_charge — AFTER the money had moved, so the charge succeeded and
    # the row stayed 'charging' forever. Anything unrecognised is stringified
    # rather than dropped: a charge reference is evidence, and evidence is worth
    # keeping in whatever shape it arrives.
    cid = (data or {}).get('id')
    if isinstance(cid, dict):
        cid = cid.get('$oid') or json.dumps(cid)
    return None if cid is None else str(cid)


def _http_post(url, body):
    data = urllib.parse.urlencode(body).encode()
    req = urllib.request.Request(url, data, method='POST')
    with urllib.request.urlopen(req, timeout=20) as r:
        return 200 <= r.status < 300, json.loads(r.read() or b'{}')


def verify_token(sender=None):
    """Is the configured token usable, and who does it bill? Never returns it."""
    s = charge_settings()
    if not s['token']:
        return {'valid': False, 'reason': 'no token in config.json'}
    if not s['user']:
        return {'valid': False, 'reason': 'no beeminder_user in config.json'}
    send = sender or _http_get
    try:
        ok, data = send('%s?auth_token=%s' % (BEEMINDER_ME_URL,
                                              urllib.parse.quote(s['token'])))
    except Exception as e:
        return {'valid': False, 'reason': 'could not reach beeminder: %s' % e}
    if not ok:
        return {'valid': False, 'reason': 'beeminder rejected the token'}
    name = (data or {}).get('username')
    if name and s['user'] and name != s['user']:
        return {'valid': False, 'reason': 'token belongs to %s, not %s' % (name, s['user'])}
    return {'valid': True, 'username': name or s['user']}


def _http_get(url):
    with urllib.request.urlopen(url, timeout=20) as r:
        return 200 <= r.status < 300, json.loads(r.read() or b'{}')


def charge_for_failure(node, ymd, reason, staked_cents, sender=None, window=None,
                       hours=None):
    """The whole money path for one judged failure. Returns the status stored.

    `staked_cents` is what the day's SEALED commitment put at stake — None
    when nothing was (charging was not armed when the window opened). Money
    moves only for a staked day while charging is still armed; everything
    else lands 'would_fire', judged and priced.

    Reserve BEFORE charging, and only the tick that won the reservation may
    call Beeminder. Every early return still leaves a row, so the day is
    judged exactly once whatever happens to the money. A failure costs the
    WHOLE stake; credit_pct is stamped 0 because judged_outcome reads it.
    """
    storage.qr_ensure_charge_columns()
    return _bill(
        staked_cents, ymd,
        lambda status, amount: storage.qr_reserve_judgment(
            node['id'], ymd, reason, status, amount,
            window=window, credit_pct=0, hours=hours),
        lambda final, charge_id, amount: storage.qr_settle_charge(
            node['id'], ymd, final, charge_id, amount),
        '%s: %s on %s' % (node['label'], reason, ymd), sender)


# THE ONE MONEY PATH, for a gate's day and a photo gate alike: price, cap,
# reserve, bill, settle. `reserve(status, amount)` writes the judgment and
# returns whether THIS call won it; `settle(final, charge_id, amount)` records
# what Beeminder said. An unstaked failure is priced for the record only.
def _bill(staked_cents, through_date, reserve, settle, note, sender):
    s = charge_settings()
    amount = int(staked_cents) if staked_cents else stake_cents(s)
    spent = storage.qr_weekly_spent_cents(through_date)
    staked = bool(staked_cents) and s['live']
    capped = staked and (spent + amount) > s['cap_cents']
    will_charge = staked and not capped

    status = 'capped' if capped else ('charging' if will_charge else 'would_fire')
    if not reserve(status, amount if will_charge else None):
        return None          # another tick owns this day; do not touch money

    if not will_charge:
        return status

    # The card fee is part of the stake, not on top of it: bill Beeminder the
    # remainder. The cap and the log keep the FULL stake — that is what the
    # failure costs. Beeminder's own $1 floor still applies to the remainder,
    # so a stake under fee + $1 costs slightly more than it says; set stakes
    # at or above that line.
    final, charge_id = beeminder_charge(s, amount - s['fee_cents'], note, sender)
    # 'failed' means nothing was sent, so it must not count against the cap.
    settle(final, charge_id, None if final == 'failed' else amount)
    return final


# ── PHOTO GATES (2026-10-30, Quentin's instruction) ───────────────────────
#
# A `!` line in a day's plan — `!12-12:10 Photo of problems 1-4 written out`
# — is a gate whose proof is PHOTOS, judged by Claude Code on the desktop
# (photo_judge.py) the way Forfeit's AI reviewer judges a photo goal: do
# these reasonably show the task done or nearly done? The range is the
# window photos are sent in; the line, its notes and its block are the task.
#
# It rides every rule a gate's day already has, in the same functions:
#
#   THE COMMITMENT   provisional on every look before the window opens (the
#                    plan's save, the judge's ticks), SEALED at the first look
#                    after, only if a look within COMMIT_LEAD_MIN saw it
#                    coming. No sealed row, no money, ever.
#   THE LOCK         the line cannot be touched once its window opens
#                    (day_plan.locked_change, refused at the plan's PUT) —
#                    except moved whole to groupings and back, which leaves
#                    the sealed row, the one thing judged, as it was.
#   ONE VERDICT      plan_gate_state is the one answer to where a gate
#                    stands, read by the settle below, the served view and the
#                    desktop's notifications alike.
#   ONE MONEY PATH   _bill, with the default stake, the switch, the fee and
#                    the GLOBAL weekly cap; only yesterday and today pay.
#
# A FAILURE IS NOT FINAL FOR AN HOUR (Quentin's instruction): a proof Claude
# rejects, a window with no proof, or a proof Claude could not judge within
# PHOTO_JUDGE_GRACE_MIN (Claude Code unreachable fails the gate — his rule)
# opens an hour to disagree. Each disagreement is an APPEAL Claude re-judges
# with everything sent; there may be several, and none is final until the
# hour ends. Nothing is charged before then, nor while an appeal sent inside
# the hour is still being judged.
PHOTO_APPEAL_MIN = 60
PHOTO_JUDGE_GRACE_MIN = 10
# The desktop judge says it is alive on every poll (20s); unheard for this
# long, it is shown as unreachable.
PHOTO_JUDGE_STALE_S = 120


def _plan_dt(ymd, minute):
    return _local_dt(ymd, '00:00') + timedelta(minutes=minute)


def plan_commit(ymd, now=None, settings=None):
    """THE COMMITMENT for one date's photo gates. Idempotent; every look calls it."""
    now = now or datetime.now()
    settings = settings or charge_settings()
    stake = stake_cents(settings) if settings['live'] else None
    rows = {(r['start_min'], r['end_min']): r for r in storage.plan_gates_on(ymd)}
    lines = day_plan.gate_lines(storage.get_day_plan(ymd)['body'])
    stamp = now.isoformat(timespec='seconds')
    for key, g in lines.items():
        if now < _plan_dt(ymd, key[0]):
            storage.plan_gate_put(ymd, key[0], key[1], g['title'], g['task'], stake, stamp, g['strict'])
    # Sealed from the ROWS, never the text: a line taken out after its window
    # opened (moved to groupings) was still committed by the look before.
    for key, r in rows.items():
        opens = _plan_dt(ymd, key[0])
        if now < opens:
            if key not in lines:
                storage.plan_gate_drop(r['id'])
        elif not r['sealed_at'] and r['charge_status'] is None and r['checked_at'] \
                and datetime.fromisoformat(r['checked_at']) >= opens - timedelta(minutes=COMMIT_LEAD_MIN):
            storage.plan_gate_seal(r['id'], stamp, r['staked_cents'] if settings['live'] else None)


# WHILE A STRICT GATE STANDS, BILLING CANNOT BE TURNED OFF (2026-12-17,
# Quentin's instruction). It stands from its `!!` line being written for a
# day not yet past its close, through its row being settled (yesterday and
# today, the days that may pay). Taking the line out before its window opens
# is still free, as for any plan line, and is the way back.
def strict_gates_standing(now=None):
    now = now or datetime.now()
    today = now.date().isoformat()
    out = []
    for ymd, body in storage.day_plans_with_strict(today):
        out += [g['title'] for key, g in day_plan.gate_lines(body).items()
                if g['strict'] and now < _plan_dt(ymd, key[1])]
    out += [g['title'] for g in storage.plan_gates_between(_date_plus(today, -1), '9999-12-31')
            if g['strict'] and g['charge_status'] is None and g['title'] not in out]
    return out


def billing_lock_refusal(change, now=None):
    """Why this change to billing is refused, or None. `change` is what a
    billing PATCH or a config PATCH would set; '' for a credential is clearing
    it. Anything that turns billing off in effect counts: disarming, a lower
    stake or weekly cap, a higher card fee, a credential removed."""
    standing = strict_gates_standing(now)
    if not standing:
        return None
    s = charge_settings()
    num = lambda k: max(0, int(change[k]))   # as the route stores it
    off = (('armed' in change and not change['armed'])
           or ('gate_charge_cents' in change and num('gate_charge_cents') < s['default_cents'])
           or ('gate_weekly_cap_cents' in change and num('gate_weekly_cap_cents') < s['cap_cents'])
           or ('gate_card_fee_cents' in change and num('gate_card_fee_cents') > s['fee_cents'])
           or any(k in change and not str(change[k] or '').strip()
                  for k in ('beeminder_auth_token', 'beeminder_user')))
    if not off:
        return None
    return ('"%s" is a strict gate (!!), so billing cannot be turned off, lowered or '
            'disconnected until it is settled' % standing[0])


def plan_lock_refusal(ymd, body, now=None, old=None, free=()):
    """Why this save of a day's plan is refused, or None (THE LOCK).

    `old` is the text it replaces (default: the stored plan). The plan route
    asks of the text a save would STORE, after the to-do sync has merged in
    what changed elsewhere — a task finished or reworded through its item."""
    now = now or datetime.now()
    now_min = int((now - _local_dt(ymd, '00:00')).total_seconds() // 60)
    old = storage.get_day_plan(ymd)['body'] if old is None else old
    title = day_plan.locked_change(old, body, now_min, free)
    if title is None:
        return None
    return ('"%s" is a gate whose window has opened, so it can no longer be added, '
            'changed or removed' % title)


def plan_gate_state(g, proofs, now=None):
    """Where a photo gate stands. THE one answer.

    state: upcoming · open · judging · met · failed (an hour to disagree) ·
    missed (final) · off (never committed, costs nothing). `final` is what the
    settle writes once it is set: (failure_reason or None, met?).
    """
    now = now or datetime.now()
    opens, closes = _plan_dt(g['date'], g['start_min']), _plan_dt(g['date'], g['end_min'])
    grace = timedelta(minutes=PHOTO_JUDGE_GRACE_MIN)
    out = {'opens': opens, 'closes': closes, 'appeal_until': None, 'fail_key': None,
           'reason': None, 'final': None, 'can_prove': False, 'can_appeal': False}
    if g['charge_status'] is not None:
        st = ('met' if g['charge_status'] == 'ok' else
              'off' if g['charge_status'] == 'n/a' else 'missed')
        return dict(out, state=st, reason=g['failure_reason'])
    if not g['sealed_at']:
        # Never committed: a line the judge did not see coming. Nothing it
        # does can cost anything; it is frozen n/a once its window has passed.
        if now < opens:
            return dict(out, state='upcoming')
        return dict(out, state='off', final=(None, False) if now >= closes else None)

    def decided(p):
        # When a proof stopped being able to change anything: judged, or
        # unjudged past the grace — which is Claude Code being unreachable.
        if p['verdict']:
            return datetime.fromisoformat(p['judged_at'])
        return datetime.fromisoformat(p['created_at']) + grace

    passed = [p for p in proofs if p['verdict'] == 'pass']
    if passed:
        return dict(out, state='met', reason=passed[-1]['reason'], final=(None, True))
    waiting = [p for p in proofs if not p['verdict'] and now < decided(p)]
    done = [p for p in proofs if p not in waiting]
    last = done[-1] if done else None
    if last:
        out['reason'] = last['reason'] if last['verdict'] else 'unjudged'
        out['fail_key'] = '%s%d' % ('' if last['verdict'] else 'u', last['id'])
    if now < opens:
        return dict(out, state='upcoming')
    if now < closes:
        return dict(out, state='judging' if waiting else ('failed' if last else 'open'),
                    can_prove=True)

    sent = [p for p in proofs if p['kind'] == 'proof']
    if not sent:
        out.update(reason=out['reason'] or 'absent', fail_key=out['fail_key'] or 'absent')
    if any(p in waiting for p in sent):
        # A proof sent inside the window is still with the judge.
        return dict(out, state='judging')
    failed_at = max([closes] + [decided(p) for p in sent])
    # A STRICT gate (`!!`) has no hour to disagree: its failure is final as
    # soon as nothing sent in the window is still with the judge.
    until = failed_at + timedelta(minutes=0 if g.get('strict') else PHOTO_APPEAL_MIN)
    out['appeal_until'] = until if until > failed_at else None
    if now < until:
        return dict(out, state='judging' if waiting else 'failed', can_appeal=True)
    if waiting:
        return dict(out, state='judging')
    reason = 'rejected' if (last and last['verdict']) else ('unjudged' if last else 'absent')
    return dict(out, state='missed', final=(reason, False))


def _plan_settle(g, now, today, lines):
    st = plan_gate_state(g, storage.plan_gate_proofs(g['id']), now)
    if not st['final']:
        return
    reason, met = st['final']
    if met:
        storage.plan_gate_reserve(g['id'], None, 'ok', None)
        return
    if not g['sealed_at']:
        storage.plan_gate_reserve(g['id'], None, 'n/a', None)
        return
    label = 'Plan: %s' % g['title']
    if g['date'] < _date_plus(today, -1):
        if storage.plan_gate_reserve(g['id'], reason, 'stale', None):
            lines.append('X   %s (%s): %s -> stale' % (label, g['date'], reason))
        return
    status = plan_charge(g, reason)
    if status is not None:
        lines.append('X   %s (%s): %s -> %s' % (label, g['date'], reason, status))


def plan_charge(g, reason, sender=None):
    return _bill(
        g['staked_cents'], g['date'],
        lambda status, amount: storage.plan_gate_reserve(g['id'], reason, status, amount),
        lambda final, charge_id, amount: storage.plan_gate_settle_charge(
            g['id'], final, charge_id, amount),
        'Plan: %s: %s on %s' % (g['title'], reason, g['date']), sender)


def plan_judge(now=None, settings=None, lines=None):
    """The photo gates' tick: commit the days around now, settle what is due."""
    now = now or datetime.now()
    today = now.date().isoformat()
    lines = [] if lines is None else lines
    for ymd in (_date_plus(today, -1), today, _date_plus(today, 1)):
        plan_commit(ymd, now, settings)
    for g in storage.plan_gates_open():
        if g['date'] >= _date_plus(today, -BACKFILL_MAX_DAYS):
            _plan_settle(g, now, today, lines)
    return lines


def photo_judge_status(now=None):
    """Is the desktop's Claude Code there to judge? Served beside every view."""
    now = now or datetime.now()
    st = storage.get_settings() or {}
    seen = st.get('photo_judge_seen_at') or None
    fresh = bool(seen) and (now - datetime.fromisoformat(seen)).total_seconds() < PHOTO_JUDGE_STALE_S
    return {'seen_at': seen, 'online': fresh and st.get('photo_judge_claude') == '1'}


def _plan_view(g, now):
    proofs = storage.plan_gate_proofs(g['id'])
    st = plan_gate_state(g, proofs, now)
    iso = lambda d: d.isoformat(timespec='seconds') if d else None
    return {'id': g['id'], 'date': g['date'], 'start_min': g['start_min'],
            'end_min': g['end_min'], 'title': g['title'], 'task': g['task'],
            'strict': bool(g.get('strict')), 'state': st['state'], 'reason': st['reason'], 'fail_key': st['fail_key'],
            'can_prove': st['can_prove'], 'can_appeal': st['can_appeal'],
            'opens': iso(st['opens']), 'closes': iso(st['closes']),
            'appeal_until': iso(st['appeal_until']),
            'committed': bool(g['sealed_at']), 'staked_cents': g['staked_cents'],
            'charge_status': g['charge_status'], 'amount_cents': g['amount_cents'],
            'notified': g['notified'],
            'proofs': [{k: p[k] for k in ('id', 'kind', 'photos', 'comment', 'verdict',
                                         'reason', 'created_at', 'judged_at')} for p in proofs]}


def plan_gates_read(ymd, now=None):
    """A date's photo gates as the app draws them, as they stand - no look."""
    now = now or datetime.now()
    return [_plan_view(g, now) for g in storage.plan_gates_on(ymd)]


def plan_gates_view(ymd, now=None):
    """The same after a look (plan_commit), with the judge's reachability."""
    now = now or datetime.now()
    plan_commit(ymd, now)
    return {'gates': plan_gates_read(ymd, now), 'judge': photo_judge_status(now)}


# INSIDE A GATE'S WINDOW HE IS TOLD (2026-12-01, Quentin's instruction): when it
# opens, and once more near its close if no photo has passed. Two channels,
# each told once: the phone (Pushover, app.py's loop on the server) and the
# desktop (photo_judge.py's poll). Nothing while a proof is being judged, once
# it is met, or for a line that was never committed — that one asks nothing.
PLAN_CLOSING_MIN = 10


def plan_gate_notice(v, now):
    """What to say about this gate right now, or None. `v` is its _plan_view."""
    if not v['committed'] or not v['can_prove'] or v['state'] not in ('open', 'failed'):
        return None
    closes = datetime.fromisoformat(v['closes'])
    lead = min(PLAN_CLOSING_MIN, (v['end_min'] - v['start_min']) / 2)
    stake = ' $%.2f at stake.' % (v['staked_cents'] / 100) if v['staked_cents'] else ''
    if closes - now <= timedelta(minutes=lead):
        left = max(1, round((closes - now).total_seconds() / 60))
        return {'kind': 'closing', 'title': '%d min left: %s' % (left, v['title']),
                'body': 'Closes at %s and no photo has passed.%s' % (v['closes'][11:16], stake)}
    return {'kind': 'open', 'title': 'Gate open: ' + v['title'],
            'body': 'Send a photo by %s.%s' % (v['closes'][11:16], stake)}


def plan_gate_notices(channel, now=None):
    """The notices this channel still owes, each with its gate's id and token."""
    now = now or datetime.now()
    today = now.date().isoformat()
    out = []
    for ymd in (_date_plus(today, -1), today):
        plan_commit(ymd, now)
        for g in storage.plan_gates_on(ymd):
            n = plan_gate_notice(_plan_view(g, now), now)
            token = n and '%s:%s' % (channel, n['kind'])
            if n and token not in g['noticed'].split():
                out.append(dict(n, id=g['id'], token=token))
    return out


def photo_judge_poll(claude, now=None):
    """The desktop judge's heartbeat. What it must judge, and what it must announce."""
    now = now or datetime.now()
    storage.set_setting('photo_judge_seen_at', now.isoformat(timespec='seconds'))
    storage.set_setting('photo_judge_claude', '1' if claude else '0')
    today = now.date().isoformat()
    queue, notify = [], []
    for ymd in (_date_plus(today, -1), today):
        plan_commit(ymd, now)
        for g in storage.plan_gates_on(ymd):
            v = _plan_view(g, now)
            grace = timedelta(minutes=PHOTO_JUDGE_GRACE_MIN)
            for p in v['proofs']:
                if not p['verdict'] and now < datetime.fromisoformat(p['created_at']) + grace \
                        and v['state'] in ('judging', 'open', 'failed'):
                    queue.append({'proof': p, 'gate': v,
                                  'earlier': [q for q in v['proofs'] if q['id'] < p['id']]})
            if v['fail_key'] and v['state'] in ('failed', 'missed') and v['fail_key'] != g['notified']:
                notify.append(v)
    return {'queue': queue, 'notify': notify, 'notices': plan_gate_notices('desktop', now)}


def photo_verdict_refusal(proof, now=None, verdict=None):
    """Why a verdict for this proof is refused, or None. Once, and in time.

    A PASS on a strict gate must say it was judged by the strict standard
    (`strict: true`): a desktop judge older than `!!` would hold it to the
    lenient one, so its pass is refused and the proof fails unjudged."""
    now = now or datetime.now()
    if not proof:
        return 'No such proof'
    verdict = verdict or {}
    if verdict.get('pass') and not verdict.get('strict'):
        g = storage.plan_gate_get(proof['gate_id'])
        if g and g.get('strict'):
            return 'A strict gate is judged by the strict standard; update the photo judge'
    if proof['verdict']:
        return 'This proof was already judged'
    if now >= datetime.fromisoformat(proof['created_at']) + timedelta(minutes=PHOTO_JUDGE_GRACE_MIN):
        return 'Too late: an unjudged proof counts as failed after %d minutes' % PHOTO_JUDGE_GRACE_MIN
    return None


def photo_proof_kind(g, now=None):
    """What sending photos to this gate now would be: 'proof', 'appeal', or a refusal."""
    now = now or datetime.now()
    if not g:
        return None, 'No such gate'
    plan_commit(g['date'], now)
    g = storage.plan_gate_get(g['id'])
    st = plan_gate_state(g, storage.plan_gate_proofs(g['id']), now)
    if st['can_prove']:
        return 'proof', None
    if st['can_appeal']:
        return 'appeal', None
    if st['state'] == 'met':
        return None, 'This gate is already met'
    if st['state'] == 'judging':
        return None, 'Claude is still judging what was sent'
    if st['state'] == 'upcoming':
        return None, 'Its window has not opened yet'
    if st['state'] == 'off':
        return None, 'This gate was never committed, so it costs nothing and takes no proof'
    return None, 'Its window and the hour to disagree are both over'


# The entry point stays at the BOTTOM of the file, and that is load-bearing:
# `if __name__ == '__main__'` runs the moment the interpreter reaches it, so
# every function judge() calls has to be defined ABOVE it. It sat mid-file and
# the charging half was ported below it, which meant the timer's judge raised
# NameError: charge_for_failure — but only on a day that actually had an
# unjudged failure to charge for. Importing the module (every test does) defines
# everything first, so the whole suite passed while production crashed.
if __name__ == '__main__':
    # Before ANY date is read. The unit file sets WorkingDirectory to the data
    # dir; run by hand from elsewhere, PT_DATA_DIR is what stops storage from
    # opening an empty tracker.db beside the code and reporting a clean run.
    _data_dir = os.environ.get('PT_DATA_DIR')
    if _data_dir and os.path.isdir(_data_dir):
        os.chdir(_data_dir)
    storage.apply_timezone()
    found = judge(verbose=True)
    # Stamped so the panel can answer "is this actually running?" — the first
    # question about a judge on a timer, and one nothing else could answer: a
    # quiet week and a dead service produce the same empty log.
    storage.set_setting('gate_judge_last_run', datetime.now().isoformat(timespec='seconds'))
    print('qr-judge: %d failure(s) recorded %s' % (len(found), datetime.now().isoformat()))
    sys.exit(0)
