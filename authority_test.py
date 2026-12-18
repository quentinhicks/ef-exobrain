"""Everything the money path reads is accounted for. Run: python authority_test.py

Fifth tripwire. The others are about WHICH DAY; this one is about WHO DECIDES.

qr_judge charges real money. Every value it reads is therefore an authority —
if a client can set it, a client can decide what it costs. That is not
hypothetical: put_flow_run once stored whatever `completed` it was sent, and
the only thing enforcing a hard metrics step was a DISABLED BUTTON driven by a
boolean the runner had cached when it opened. A stale tab, a second device or
a replayed PUT completed a gated run with metrics unanswered, and the gate
judged the day satisfied. (The routine gate and its runner are gone since
2026-10-05; the rule they taught stays.)

So the rule: ANYTHING THE MONEY PATH READS IS RECOMPUTED WHERE IT IS WRITTEN.
A client's flag is a request, never a verdict.

What makes this mechanical rather than a good intention: the list of things
the judge reads is not curated by hand, it is SCANNED out of qr_judge.py. Every
storage.* call it makes must be declared below with what guards it. The judge
reaching for something new fails this test until someone says who decides it.

Companions: resolution_test, ledger_test, dayrule_test, daybook_test.
"""

import ast
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(tempfile.mkdtemp())
sys.path.insert(0, HERE)

import storage          # noqa: E402

# storage function the judge calls -> who decides the value it returns.
#
# "written by the judge" and "config, not client data" are real answers. What
# is not an answer is silence, which is what this file exists to prevent.
READS = {
    # ── things a CLIENT can influence, and what re-decides them ──
    'qr_get_nodes':
        'qr_node — every field change goes through qr_judge.apply_node_patch, '
        'which PENDS anything it cannot prove tighter (24h).',
    'qr_get_override':
        'qr_override — guarded by qr_judge.override_locked: within 24h of the '
        'day\'s close it can no longer be created, moved OR removed.',
    'qr_overrides_between':
        'same rows, read for the ✓/✗ history.',
    'qr_scans_in_window':
        'qr_scan — written ONLY by qr_scan_server from a real scan; the QR '
        'token is the secret and the geofence is checked there. No app route '
        'writes it. `proof` is decided the same way: the scan server writes '
        '"tag" only after ntag.verify accepts the CMAC of the tap and '
        'storage.nfc_accept_tap claims a read counter the tag has never used — '
        'a client cannot ask for it, and qr_judge.scan_satisfies is the one '
        'place that says which proof clears which gate. Each row carries its '
        'tag\'s `tag_days` (qr_gate_tag.days_of_week): written only through PATCH '
        '/api/accountability/tags/<id>, which PENDS more days 24h on a tag-only '
        'gate and refuses fewer if a running day would be left uncovered '
        '(qr_judge.uncovered_days); a due easing is applied in the read itself.',
    'qr_scans_between':
        'same rows, read for the ✓/✗ history.',
    'qr_tags_for_node':
        'qr_gate_tag — the same assignment rows a scan\'s `tag_days` comes off, '
        'written through the same doors (above). Read by qr_judge ONLY for '
        'WORDS (tags_clearing → refusal_words: "on a Tuesday it takes Dillon '
        'gym"); no verdict or charge asks it — '
        'scan_refusal decides off the scan\'s own tag_days (2026-11-17).',
    'schedule_resolver':
        'schedule_source — a gate\'s source change runs through '
        'qr_judge.is_loosening (window_within, day by day) and pends if looser.',

    # ── photo gates (2026-10-30): a `!` line in a day's plan ──
    'get_day_plan':
        'day_plan — his text, written through PUT /api/day-plan, which refuses '
        'any save that adds, removes, crosses out, moves or rewords a `!` line '
        'whose window has opened (qr_judge.plan_lock_refusal over '
        'day_plan.locked_change). Before it opens the text is free, and the '
        'judge reads it only to write a PROVISIONAL row; what is sealed at the '
        'opening is what is judged.',
    'plan_gate_proofs':
        'plan_gate_proof — the photos are his, taken only inside the window or '
        'the hour after a failure (qr_judge.photo_proof_kind, decided here on '
        'this box\'s clock). The VERDICT is the desktop judge\'s (photo_judge.py, '
        'Claude Code): written ONCE (plan_gate_verdict guards verdict IS NULL), '
        'only inside PHOTO_JUDGE_GRACE_MIN of the proof (photo_verdict_refusal), '
        'and never by the assistant (the route refuses X-QPA-Actor). The honest '
        'weak spot, stated: the route has no auth, so a verdict is believed '
        'from whoever on the LAN posts it first — the honor system the link '
        'gates already run on. A missing verdict fails the gate; nothing '
        'defaults to a pass.',
    'plan_gate_get': 'the judge\'s own photo-gate rows, read back.',
    'plan_gates_on': 'the judge\'s own photo-gate rows, read back.',
    'plan_gates_open': 'the judge\'s own photo-gate rows — what is still to settle.',
    'plan_gates_between': 'the judge\'s own photo-gate rows; read only to REFUSE turning billing '
        'off while a strict one is unsettled (billing_lock_refusal) — it can stop a loosening, '
        'never move money.',
    'day_plans_with_strict': 'his plan text (the plan PUT, under day_plan.locked_change); read '
        'only to REFUSE turning billing off while a `!!` line stands. A client writing one can '
        'only make billing harder to turn off, never cheaper.',
    'plan_gate_put': 'written BY the judge before a window opens; refuses a sealed row in its own WHERE.',
    'plan_gate_seal': 'written BY the judge at the first look after the window opens.',
    'plan_gate_drop': 'written BY the judge; refuses a sealed or judged row in its own WHERE.',
    'plan_gate_reserve': 'written BY the judge; the guarded UPDATE is the lock.',
    'plan_gate_settle_charge': 'written BY the judge, after the API call.',

    # ── a change dated forward (2026-08-17) ──
    'effective_date_for':
        'not data — the ONE rounding rule turning "when does this land" into '
        '"which day does it govern". Rounds UP off midnight, so a change '
        'landing mid-afternoon governs the NEXT day: overstating a loosening '
        'would show a gate as relaxed on a day still being judged.',
    'row_as_of':
        'not data — layers dated changes onto a row for a FUTURE day, which is '
        'how the calendar draws Wednesday. Past and today cannot be affected: '
        'anything effective by today has an apply_at that has already passed, '
        'so it is written into the row and there is nothing left to layer. The '
        'judge therefore reads exactly what it read before this existed.',
    'falsy':
        'not data — the one test for a switched-off flag, shared because a '
        'queued `active` arrives as the string "0", which is TRUE in Python. '
        'The projection has to read it exactly the way the judge does.',

    # ── things the judge writes itself, or config ──
    'qr_reserve_judgment': 'written BY the judge; the insert is the lock.',
    'qr_settle_charge': 'written BY the judge, after the API call.',
    # THE COMMITMENT (2026-10-01): written ONLY by qr_judge.judge (_commit),
    # from the node and settings as the judge reads them; no route writes it.
    'qr_get_commitment': 'the judge\'s own commitment rows - nothing else writes them.',
    'qr_put_commitment': 'written BY the judge before a window opens.',
    'qr_seal_commitment': 'written BY the judge when the window opens.',
    'qr_drop_commitment': 'written BY the judge; refuses a sealed row in its own WHERE.',
    'qr_sealed_window': 'the judge\'s own sealed rows, read back.',
    'qr_judgment_exists': 'the judge\'s own rows — the anti-double-judge guard.',
    'qr_judgments_between': 'the judge\'s own rows — a closed day is read back.',
    'qr_last_judged_date': 'the judge\'s own rows — how far the backfill walks.',
    'qr_bucket_before':
        'the judge\'s own rows. The hours bucket is STAMPED on the judgment '
        'that closed each day and read back off it, never re-derived by '
        'walking the entries — a running total that was re-derived would let '
        'a correction to last Tuesday silently change what Wednesday was '
        'charged against. Nothing but qr_reserve_judgment writes the column.',
    'study_entry_minutes':
        'Quentin, on the honor system, and deliberately — the commitment is '
        'made against his own report of the day. What the client does NOT '
        'decide is anything downstream: the requirement, the bucket and the '
        'verdict are all computed here from this number plus frozen rows, and '
        'none of them is ever sent. The write route pins the day explicitly '
        'and refuses one whose window has closed, so the single thing a stale '
        'tab could do — file tonight\'s minutes under a day already judged — '
        'is refused at the door.',
    'qr_weekly_spent_cents': 'the judge\'s own rows — the cap.',
    'gate_miss_streak':
        'the judge\'s own verdict rows (qr_charge_log, plan_gate — written only '
        'by qr_reserve_judgment / plan_gate_reserve from a settle), counted from '
        'setting.gate_streak_since, stamped once by init_db and REFUSED by PATCH '
        '/api/settings. Read only where a day is committed, so the price is sealed.',
    'qr_apply_due_pending_changes': 'lands easings that already waited 24h.',
    'qr_ensure_charge_columns': 'schema, not data.',
    'get_settings': 'config: the four charging locks and the timezone.',
    'set_setting': 'writes gate_judge_last_run, so the panel can say it ran.',
    'apply_timezone': 'the clock the whole judgment runs on.',
    '_adopt_gate_schedules': 'schema adoption, additive.',
    'QR_NODE_FIELDS':
        'not data — the allowlist of node columns a pending may land on, and '
        'the set apply_node_patch classifies. A field added here waits 24h '
        'until someone writes its is_loosening branch (the fallthrough proves '
        'nothing tighter), which is the point of that inversion.',
}

# -- WHERE THE ANSWER COMES FROM (2026-08-21, Quentin's instruction) --------
#
# The reads above say WHO decides each value. This half says WHERE it lives:
# every gate fact the money path judges on must come off THIS box - its sqlite
# and its config.json - and never off the wire. The system WAS a Cloudflare
# Worker holding its own D1 copy of the gates until 2026-08-08, so "the judge
# asked a remote for the window" is not a hypothetical failure, it is the
# previous architecture. A leftover fetch would look entirely ordinary and
# would mean money moving on numbers this machine cannot show you.
#
# So the file gets exactly two doors out, and both are the PAYMENT RAIL rather
# than a data source: the charge itself, and the token check. Anything else
# reaching for the network fails here. The PROOF path (the scan server, the tag
# verifier) gets no door at all - it decides presence from the request in front
# of it and the keys in config.json, and asks nobody.
ALLOWED_URLS = {
    'https://www.beeminder.com/api/v1/charges.json':
        'the charge itself - money OUT. It carries no gate fact back IN.',
    'https://www.beeminder.com/api/v1/users/me.json':
        'does the configured token work, and who does it bill. Reads no gate.',
}
NET_DOORS = {'_http_post', '_http_get'}             # the only two that may open one
NET_CALLERS = {'beeminder_charge', 'verify_token'}  # and the only two that may ask
REMOTE_MODULES = ('requests', 'httpx', 'aiohttp', 'aggregator', 'gspread')
LOCAL_ONLY = ['qr_scan_server.py', 'ntag.py']       # the proof path asks nobody


def _functions(tree):
    # Every function in the file, nested ones included: a closure inside judge()
    # is still judge()'s reach.
    return [(n.name, n) for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _names_in(node):
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    return names | {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}


def check_sources(fails):
    with open(os.path.join(HERE, 'qr_judge.py'), encoding='utf-8') as f:
        tree = ast.parse(f.read())

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and node.value.startswith(('http://', 'https://')):
            if node.value not in ALLOWED_URLS:
                fails.append('qr_judge names the URL %s - the money path may '
                             'reach beeminder and nothing else' % node.value)

    for name, fn in _functions(tree):
        used = _names_in(fn)
        if 'urlopen' in used and name not in NET_DOORS:
            fails.append('qr_judge.%s opens the network itself - only %s may, '
                         'and only to charge'
                         % (name, ' / '.join(sorted(NET_DOORS))))
        reached = used & NET_DOORS
        if reached and name not in NET_CALLERS | NET_DOORS:
            fails.append('qr_judge.%s reaches %s - a gate fact is read off this '
                         'box, never the wire'
                         % (name, ', '.join(sorted(reached))))

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            named = [a.name for a in node.names]
            if isinstance(node, ast.ImportFrom):
                named.append(node.module or '')
            for n in named:
                if (n or '').split('.')[0] in REMOTE_MODULES:
                    fails.append('qr_judge imports %s - it judges on local '
                                 'storage and config.json, nothing else' % n)

    for fname in LOCAL_ONLY:
        with open(os.path.join(HERE, fname), encoding='utf-8') as f:
            body = f.read()
        for bad in ('urlopen', 'requests.', 'http://', 'https://'):
            if bad in body:
                fails.append('%s mentions %s - the PROOF path decides presence '
                             'from the tap in front of it, and asks nobody'
                             % (fname, bad))

    if not fails:
        for url, why in sorted(ALLOWED_URLS.items()):
            print('PASS  out to %s' % url)
            print('        %s' % why)
        print('PASS  every gate fact the judge charges on is read off this box')


CALL_RE = re.compile(r'storage\.([a-zA-Z_][a-zA-Z0-9_]*)')


def main():
    with open(os.path.join(HERE, 'qr_judge.py'), encoding='utf-8') as f:
        src = f.read()

    called = sorted({m for m in CALL_RE.findall(src) if m})
    fails = []

    for name in called:
        if name not in READS:
            fails.append(f'qr_judge calls storage.{name}, and nothing says who '
                         f'decides what it returns')
            continue
        if getattr(storage, name, None) is None:
            fails.append(f'storage.{name} is declared here but no longer exists')
            continue
        print(f'PASS  storage.{name}')

    for name in sorted(READS):
        if name not in called and getattr(storage, name, None) is not None:
            print(f'STALE storage.{name} — the judge no longer calls it')

    check_sources(fails)

    if fails:
        print('\n%d unaccounted money-path read(s):' % len(fails))
        for f in fails:
            print('  FAIL  ' + f)
        print("""
qr_judge charges real money, so everything it reads is an AUTHORITY. Say who
decides the value: the judge itself, config, a surface that cannot be reached
by a client — or, if a client CAN set it, name the server-side recomputation
that re-decides it at the write. A client's flag is a request, never a
verdict.""")
        return 1

    print('\nEvery money-path read says who decides it.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
