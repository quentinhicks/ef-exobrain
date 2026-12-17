"""A day's plan, written as text. Run: python day_plan_test.py

What this file holds (2026-10-28, Quentin's design "Calendar Plan"):

  1. The grammar (day_plan.py): a time range read forward through the day,
     an optional category before a colon, `@ place`, an indented line nested
     in the one above (the parent stretching to cover it), a `*` line a note
     inside its block, and anything else reported rather than guessed at.
  2. The plan is drawn by the one resolution (block_segments_for): filed
     under the area its category names, wearing that category's colour,
     at a named location — and nothing about it is stored but the text.
  3. A plan REPLACES the day (2026-11-20, "Calendar To-dos" 9a, reversing
     "only the hours it names"): the week's blocks, the one-offs and the
     timed events of a planned date are not in force, and come back whole
     when it is cleared.
  4. The route keeps the date in its path and refuses a body that is not text.
  5. (2026-11-20) A `*` line is a TASK: a to-do item, its id in hex on the
     line, placed on the day; a `@ PLACE.` line is a frame; nesting goes to
     any depth; a name's colour follows the word rule.
  6. The text and the items agree through every door: minting, renaming,
     crossing out, finishing elsewhere, undoing, removing a line, placing an
     action on a planned day, and a field that was a round trip behind.
"""

import os
import sys
import tempfile
from datetime import date as date_cls, datetime, timedelta

os.chdir(tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import day_plan         # noqa: E402
import storage          # noqa: E402

storage.init_db()
storage.set_setting('last_backup_date', date_cls.today().isoformat())

import app as app_mod    # noqa: E402

client = app_mod.app.test_client()
fails = []


def check(label, cond, got=''):
    print(f'{"PASS" if cond else "FAIL"}  {label}' + ('' if cond else f'\n        got: {got}'))
    if not cond:
        fails.append(label)


# ── 1. the grammar ──
P = day_plan.parse('''8:55-9:10. Daily to-do list
9:10-9:40 COS333: Miscellaneous tasks
* Send task assignments email
11-1. ENT200: Read poetry book
3:30-4:45. COS333:
  3:30-4:45. A3
  4:45-5:30. Meeting with Angelina Ji
6:15-6:45. Eat dinner @ Quad
10-1. Late
what is this''')
items = P['items']
spans = [(i['start'], i['end']) for i in items]
check('times read forward: 8:55am, 11-1 is 11:00-13:00, 3:30 is 15:30',
      spans[:3] == [(535, 550), (550, 580), (660, 780)], spans)
check('a range past midnight runs into the next day (22:00-01:00)', spans[-1] == (1320, 1500), spans)
check('a category before the colon', items[1]['cat'] == 'COS333' and items[1]['title'] == 'Miscellaneous tasks')
check('a * line is a task in the block above it', items[1]['notes'] == ['Send task assignments email']
      and items[1]['tasks'] == [{'text': 'Send task assignments email', 'id': None, 'struck': False, 'line': 3}],
      items[1]['tasks'])
nest = items[3]
check('indented lines nest, inheriting the category',
      [k['title'] for k in nest['kids']] == ['A3', 'Meeting with Angelina Ji']
      and all(k['cat'] == 'COS333' for k in nest['kids']))
check('the parent stretches to cover its children', (nest['start'], nest['end']) == (930, 1050))
check('a parent with no title is called by its category', day_plan.label_of(nest) == 'COS333')
check('@ names a place apart from the title', items[4]['title'] == 'Eat dinner' and items[4]['loc'] == 'Quad')
check('an unreadable line is reported with its number',
      P['skipped'] == [{'n': 10, 'text': 'what is this'}], P['skipped'])
check('blank text is no plan', day_plan.parse('  \n') == {'items': [], 'frames': [], 'skipped': []})
zero = day_plan.parse('0-1:30 Sleep\n13-14 Lunch')['items']
check('hour 0 is midnight and an hour over 12 is 24-hour',
      [(i['start'], i['end']) for i in zero] == [(0, 90), (780, 840)], zero)

# Crossed out with ~~ … ~~: on one line, across lines, a parent and its kids.
X = day_plan.parse('''8-9 Gym
~~9-10 COS333: Problem set~~
* a note under a crossed block
~~10-11 Lunch
11-12 Walk~~
1-2 ENT200:
  1-2 Write
  ~~2-3 Read~~
~~4-6 Club:
  4-5 Meet
  * agenda~~
7-8 Dinner ~~with Sam~~
~~not a time line~~
9-10 Open ~~ended''')
xi = X['items']
check('a line wrapped in ~~ is crossed out, its times still read',
      [(i['title'] or i['cat'], i['struck']) for i in xi] ==
      [('Gym', False), ('Problem set', True), ('Lunch', True), ('Walk', True),
       ('ENT200', False), ('Club', True), ('Dinner', False), ('Open ~~ended', False)], xi)
check('a ~~ spanning lines crosses out each of them', xi[2]['struck'] and xi[3]['struck'])
check('a crossed-out block keeps its times', (xi[1]['start'], xi[1]['end']) == (540, 600), xi[1])
check('a task under a crossed block is crossed too', xi[1]['notes'] == []
      and [t['struck'] for t in xi[1]['tasks']] == [True], xi[1])
ent = xi[4]
check('a crossed-out child is crossed; its sibling is not',
      [(k['title'], k['struck']) for k in ent['kids']] == [('Write', False), ('Read', True)], ent['kids'])
check('a parent stretches only over the children it still draws',
      (ent['start'], ent['end']) == (780, 840), (ent['start'], ent['end']))
check('crossing out a parent crosses out what is nested in it', all(k['struck'] for k in xi[5]['kids']))
check('struck words inside a kept line are dropped from it', xi[6]['title'] == 'Dinner', xi[6])
check('a crossed-out line that is not a block is not reported as skipped', X['skipped'] == [], X['skipped'])
check('an unclosed ~~ is only text', xi[7]['title'] == 'Open ~~ended' and not xi[7]['struck'])

# ── 2 + 3. drawn by the one resolution, taking only its own hours ──
day = date_cls.today().isoformat()
conn = storage.get_conn()
conn.execute("INSERT INTO area (name) VALUES ('COS333')")
area_id = conn.execute("SELECT id FROM area WHERE name = 'COS333'").fetchone()['id']
conn.execute("INSERT INTO location (name, lat, lng) VALUES ('Quad', 40.3, -74.6)")
conn.execute('INSERT INTO recurring_block (label, color, day_of_week, start_time, end_time) '
             "VALUES ('COS333', '#4f7394', ?, '07:00', '08:00')", (date_cls.today().weekday(),))
conn.execute('INSERT INTO recurring_block (label, color, day_of_week, start_time, end_time) '
             "VALUES ('deep work', '#5f7f54', ?, '09:00', '17:00')", (date_cls.today().weekday(),))
conn.commit()
conn.close()
one_off = storage.create_day_block(day, 12 * 60, 14 * 60, 'Lab', '#c8828c')

before = storage.block_segments_for(day)
r = client.put(f'/api/day-plan/{day}', json={'body': '9-10 COS333: Problem set\n'
                                                      '* start with Q3\n'
                                                      '1-2 Lunch @ Quad\n'
                                                      '3-5 ENT200:\n'
                                                      '  3-4 Read\n'
                                                      '  4-5 Write'})
check('PUT saves the text', r.status_code == 200 and r.get_json()['body'].startswith('9-10'), r.get_json())
segs = storage.block_segments_for(day)
plan = [s for s in segs if s.get('plan_date') == day]
check('three plan blocks, nested ones riding inside', len(plan) == 3 and len(plan[2]['kids']) == 2, plan)
ps = plan[0]
check('filed under the area its category names', ps['area_id'] == area_id, ps)
check("wearing that category's colour", ps['color'] == '#4f7394', ps['color'])
check('carrying its * lines as tasks, each with an id written in',
      [t['text'] for t in ps['tasks']] == ['start with Q3'] and ps['tasks'][0]['id'], ps['tasks'])
check('a known place is the location, not the title',
      plan[1]['label'] == 'Lunch' and plan[1]['location_id'], plan[1])
check('an unknown category files under nothing, in a colour of its own',
      plan[2]['area_id'] is None and plan[2]['color'] == storage._hash_color('ENT200'), plan[2])
check('a plan is no weekly and no one-off block', all(s['block_id'] is None and s['day_block_id'] is None
                                                     for s in plan))
check('by default a plan keeps the day: the week stands around its hours',
      any(not s.get('plan_date') for s in segs)
      and not any(not s.get('plan_date') and any(p['start'] < s['end'] and s['start'] < p['end'] for p in plan)
                  for s in segs), segs)
r = client.put(f'/api/day-plan/{day}', json={'replaces': True})
check('the switch is served', r.status_code == 200 and r.get_json()['replaces'] is True, r.get_json())
segs = storage.block_segments_for(day)
check('switched on, a plan replaces the day: no weekly block and no one-off is in force on it',
      all(s.get('plan_date') for s in segs), segs)
check('a day with no plan refuses the switch',
      client.put('/api/day-plan/2040-01-01', json={'replaces': True}).status_code == 409)
check('nothing but the text is stored', storage.get_conn().execute(
    'SELECT COUNT(*) FROM day_block').fetchone()[0] == 1)
check('the calendar read carries the plan', client.get(
    f'/api/calendar/days?from={day}&to={day}').get_json()[day]['plan']['body'].startswith('9-10'))

client.put(f'/api/day-plan/{day}', json={'body': '~~10-11 Errands~~\n'
                                                  '3-4 ENT200:\n'
                                                  '  3-4 Write\n'
                                                  '  ~~4-5 Read~~'})
segs = storage.block_segments_for(day)
check('a crossed-out block draws nothing', not any(s['label'] == 'Errands' for s in segs), segs)
ent = [s for s in segs if s.get('plan_date') == day]
check('the parent draws with the child it keeps, without the crossed one',
      [(s['start'], s['end'], [k['label'] for k in s['kids']]) for s in ent] == [(900, 960, ['Write'])], ent)

client.put(f'/api/day-plan/{day}', json={'body': '   '})
check('blank text clears it, and the day comes back whole', storage.block_segments_for(day) == before)
check('...with no row left', storage.get_conn().execute('SELECT COUNT(*) FROM day_plan').fetchone()[0] == 0)

# ── 5. the events it covers, decided once and served ──
conn = storage.get_conn()
conn.execute("INSERT INTO calendar_source (name, url, color) VALUES ('Mine', 'x', '#888888')")
src = conn.execute('SELECT id FROM calendar_source').fetchone()['id']
for uid, summary, s, e, allday in (('e1', 'Gym', f'{day}T08:30:00', f'{day}T09:30:00', 0),
                                   ('e2', 'Office hours', f'{day}T10:30:00', f'{day}T11:00:00', 0),
                                   ('e3', 'Holiday', day, day, 1)):
    conn.execute('INSERT INTO gcal_event (uid, summary, start, end, allday, source_id) VALUES (?,?,?,?,?,?)',
                 (uid, summary, s, e, allday, src))
conn.commit()
conn.close()
covered = lambda: {e['summary']: e['plan_covered'] for e in storage.get_gcal_events()}
check('with no plan, no event is covered', not any(covered().values()), covered())
client.put(f'/api/day-plan/{day}', json={'body': '9-10 COS333: Problem set'})
check('a plan that keeps the day covers no event', not any(covered().values()), covered())
client.put(f'/api/day-plan/{day}', json={'replaces': True})
check('every timed event of a planned day is covered; an all-day one is not',
      covered() == {'Gym': True, 'Office hours': True, 'Holiday': False}, covered())
check('the calendar read serves the flag', all('plan_covered' in e for e in client.get('/api/gcal').get_json()))
panel = [r['label'] for r in storage.get_engage_day()['rows'] if r['kind'] == 'event']
check("the NOW panel's day skips the covered events", panel == [], panel)
client.put(f'/api/day-plan/{day}', json={'body': '~~9-10 COS333: Problem set~~'})
check('a crossed-out block still hides the event under it', covered()['Gym'] is True, covered())
client.put(f'/api/day-plan/{day}', json={'body': ''})
check('clearing the plan uncovers it', not any(covered().values()), covered())

# ── 4. the route ──
check('a bad date is refused', client.put('/api/day-plan/today', json={'body': 'x'}).status_code == 400)
check('a body that is not text is refused', client.put(f'/api/day-plan/{day}', json={}).status_code == 400)

# ── 5. the grammar's new lines: frames, any depth, the colour rule ──
G = day_plan.parse('''7:30-9. CWR201: Library
  7:30-7:40. Walk to Firestone
  7:40-9. Find book, read
    7:40-8:15. Find book
    8:15-9. Read
2-3. Later
3:45-6. @ STOKES.
* bring the badge [1f]
~~4-5. @ GONE.~~''')
lib = G['items'][0]
check('nesting goes to any depth, each level its parent category',
      [k['title'] for k in lib['kids'][1]['kids']] == ['Find book', 'Read']
      and lib['kids'][1]['kids'][1]['cat'] == 'CWR201', lib)
check('an @ PLACE. line is a frame, read as daytime, carrying its tasks',
      [(f['label'], f['start'], f['end'], [t['id'] for t in f['tasks']]) for f in G['frames']]
      == [('STOKES', 945, 1080, [0x1f])], G['frames'])
check('a frame takes no hours and moves no reading', [i['title'] for i in G['items']] == ['Library', 'Later']
      and G['items'][1]['start'] == 840, G['items'])
check('a struck task line, its words and its id',
      day_plan.parse('9-10 X\n* ~~Submit~~ [2b2]')['items'][0]['tasks']
      == [{'text': 'Submit', 'id': 0x2b2, 'struck': True, 'line': 2}])
groups = ([('COS333', '#4f7394'), ('Wind down', '#827dc8')], [('Stokes Schedule', '#c8aa64')])
check('a name wears the block or area its words name', storage._name_color(groups, 'COS333') == '#4f7394')
check('...else a calendar sharing a word (filler words skipped)',
      storage._name_color(groups, '@ STOKES') == '#c8aa64'
      and storage._name_color(groups, 'the schedule') == storage._hash_color('the schedule'))
check('...else its own pastel, the same every time',
      storage._name_color(groups, 'ENT200') == storage._hash_color('ENT200') == storage._hash_color('ent200'))
check('no category is neutral grey', storage._name_color(groups, '') == storage.PLAN_NO_CATEGORY)

# ── 6. a plan's tasks ARE the to-do items ──
# Tomorrow, so the gate line below has not opened yet whatever the clock says.
day = (date_cls.today() + timedelta(days=1)).isoformat()


def item(i):
    r = storage.get_conn().execute('SELECT * FROM inbox_item WHERE id = ?', (i,)).fetchone()
    return dict(r) if r else None


def placed(i):
    return [(p['minute'], p['anchor']) for p in storage.get_engage_placements(day) if p['item_id'] == i]


def put(body, base=None):
    j = {'body': body}
    if base is not None:
        j['base'] = base
    return client.put(f'/api/day-plan/{day}', json=j).get_json()


def ids_of(body):
    return [t['id'] for t in day_plan.tasks_of(body)[0]]


p = put('12:40-2. COS333: A4\n  * Finish Q3\n  * x\n!3-3:10 Photo\n* photo of Q3\n5-6. Rest')
q3 = ids_of(p['body'])[0]
check('a new task line is minted an item, its id written onto the line',
      f'* Finish Q3 [{q3:x}]' in p['body'] and item(q3)['content'] == 'Finish Q3'
      and item(q3)['status'] == 'active', p['body'])
check('...filed under the area its category names, placed at its line', item(q3)['area_id'] == area_id
      and placed(q3) == [(760, 'plan')], (item(q3), placed(q3)))
check('a one-letter task is not minted yet', '* x\n' in p['body'] + '\n', p['body'])
photo = ids_of(p['body'])[2]   # [Finish Q3, x (no id yet), photo of Q3]
check("a gate's * line is a to-do too, placed at the gate's line",
      item(photo) and item(photo)["content"] == "photo of Q3" and placed(photo) == [(900, "plan")], (item(photo), placed(photo)))
check("...and its id is not part of what the gate is judged on",
      day_plan.gate_lines(p['body'])[(900, 910)]['task'] == 'Photo\n- photo of Q3', day_plan.gate_lines(p['body']))
body = p['body']
p = put(body.replace('Finish Q3', 'Finish Q3 and Q4'))
check('a line reworded rewords its item', item(q3)['content'] == 'Finish Q3 and Q4', item(q3))
storage.update_inbox_item(q3, content='Q3, Q4')
check('an item reworded elsewhere rewords its line',
      f'* Q3, Q4 [{q3:x}]' in storage.get_day_plan(day)['body'], storage.get_day_plan(day)['body'])
body = storage.get_day_plan(day)['body']
snap = storage.get_inbox_snapshot(q3)
p = put(body.replace('* Q3, Q4', '* ~~Q3, Q4~~'))
check('crossing a line out finishes its item', item(q3) is None and '~~Q3, Q4~~' in p['body'], p['body'])
storage.restore_inbox_item(snap)
check("the finish's undo puts the item back and uncrosses its line",
      item(q3) and f'* Q3, Q4 [{q3:x}]' in storage.get_day_plan(day)['body'], storage.get_day_plan(day)['body'])
storage.delete_inbox_item(q3)
body = storage.get_day_plan(day)['body']
check('finished anywhere else, its line is crossed out', '~~Q3, Q4~~' in body, body)
p = put(body.replace('~~Q3, Q4~~', 'Q3, Q4'), base=body)
check('uncrossing it by hand brings the item back under its id',
      item(q3) and item(q3)['content'] == 'Q3, Q4' and placed(q3) == [(760, 'plan')], (item(q3), p['body']))
stale = p['body'].replace('~~', '')
storage.delete_inbox_item(q3)
p = put(p['body'].replace('Q3, Q4', 'Q3, Q4'), base=p['body'])
check('a field that never saw the finish cannot undo it', item(q3) is None
      and '~~Q3, Q4~~' in p['body'], p['body'])

p = put('9-10. COS333: Set\n  * Read the spec')
spec = ids_of(p['body'])[0]
p2 = put('9-10. COS333: Set\n  * Read the spec\n  * Write tests', base='9-10. COS333: Set\n  * Read the spec')
check('a field a round trip behind is matched back by its words, not minted twice',
      ids_of(p2['body'])[0] == spec and storage.get_conn().execute(
          "SELECT COUNT(*) FROM inbox_item WHERE content = 'Read the spec'").fetchone()[0] == 1, p2['body'])
tests = ids_of(p2['body'])[1]
p3 = put('9-10. COS333: Set', base=p2['body'])
check('a line removed takes its item off the day, and the item stays',
      placed(tests) == [] and item(tests) and item(tests)['status'] == 'active', placed(tests))

conn = storage.get_conn()
conn.execute('INSERT INTO recurring_block (label, color, day_of_week, start_time, end_time) '
             "VALUES ('ENT200', '#c8828c', ?, '16:30', '19:00')", (date_cls.fromisoformat(day).weekday(),))
conn.commit()
conn.close()
p = put('3:45-4:45. Meet\n4:45-7. ENT200: Readings')
read = storage.create_inbox_item('Do ENT200 reading', 'active')['id']
storage.set_engage_placement(day, read, 990)      # on the ENT200 block, 16:30
body = storage.get_day_plan(day)['body']
check('an action placed on the day is written under the plan line of its block',
      body == f'3:45-4:45. Meet\n4:45-7. ENT200: Readings\n  * Do ENT200 reading [{read:x}]'
      and placed(read) == [(1005, 'plan')], (body, placed(read)))
p = put('3:45-4:45. Meet\n4:45-7. ENT200: Readings', base='3:45-4:45. Meet\n4:45-7. ENT200: Readings')
check('a field that never saw it does not take it off the day',
      f'[{read:x}]' in p['body'] and placed(read), p['body'])
storage.delete_engage_placement(day, read)
check('taken off the day elsewhere, its line goes', f'[{read:x}]' not in storage.get_day_plan(day)['body'])

nested = '7:30-9. CWR201: Library\n  7:30-7:40. Walk\n  7:40-9. Read\n    7:40-8:15. Find book'
put(nested, base=storage.get_day_plan(day)['body'])
walk = storage.create_inbox_item('Bring card', 'active')['id']
book = storage.create_inbox_item('Call number', 'active')['id']
storage.set_engage_placement(day, walk, 450)      # picked on Walk, which starts with its parent
storage.set_engage_placement(day, book, 460)      # picked on Find book, inside Read
body = storage.get_day_plan(day)['body']
check('placed on a nested block, a task goes under THAT block, not the parent sharing its minute',
      f'  7:30-7:40. Walk\n    * Bring card [{walk:x}]' in body
      and f'    7:40-8:15. Find book\n      * Call number [{book:x}]' in body, body)

p = put('3:45-6. @ STOKES.\n* bring the badge')
fr = p['frames'][0]
badge = ids_of(p['body'])[0]
check('a frame is served with its tasks, minted like any other',
      fr['label'] == 'STOKES' and fr['tasks'][0]['id'] == badge and placed(badge) == [(945, 'plan')], p)
put('')
check('clearing the plan takes its tasks off the day, and keeps them', placed(badge) == [] and item(badge))

# ── 7. the day beneath a plan, served while it is written ──
p = put('3:45-4:45. Meet')
client.put(f'/api/day-plan/{day}', json={'replaces': True})
rows = client.get(f'/api/calendar/days?from={day}&to={day}').get_json()[day]
check('a planned day serves the day it replaced, beside its own blocks',
      [s['label'] for s in rows['beneath']] == ['ENT200']
      and all(s.get('plan_date') for s in rows['segments']), rows)
put('')
check('an unplanned day has nothing beneath it',
      'beneath' not in client.get(f'/api/calendar/days?from={day}&to={day}').get_json()[day])

# ── 8. a gate's tasks under its lock (its window opened at midnight today) ──
today = date_cls.today().isoformat()
storage.set_day_plan(today, '!0-0:10 Photo of the set\n* Q1\n* Q2')
body = storage.get_day_plan(today)['body']
q1, q2 = ids_of(body)
r = client.put(f'/api/day-plan/{today}', json={'body': body.replace('* Q1', '* ~~Q1~~'), 'base': body})
check('a task under an open gate may be crossed out — done is not a change to the gate',
      r.status_code == 200 and item(q1) is None, r.get_json())
body = r.get_json()['body']
r = client.put(f'/api/day-plan/{today}', json={'body': body.replace('* Q2', '* Q2 and Q3'), 'base': body})
check('...but not reworded: the lock still holds the text', r.status_code == 409 and item(q2)['content'] == 'Q2', r.get_json())
storage.update_inbox_item(q2, content='Q2, all parts')
r = client.put(f'/api/day-plan/{today}', json={'body': body, 'base': body})
check('reworded through its item, a field that never saw it is not refused: the item wins',
      r.status_code == 200 and f'* Q2, all parts [{q2:x}]' in r.get_json()['body'], r.get_json())
r = client.put(f'/api/day-plan/{today}', json={'body': '', 'base': body})
check('and a base cannot talk the lock out of removing the gate', r.status_code == 409, r.get_json())

# ── 9. a grouping reads as its plan line would ──
check('a line\'s words split and join back as written',
      day_plan.split_label('COS333: A4 @ Quad') == ('COS333', 'A4', 'Quad')
      and day_plan.join_label('COS333', 'A4', 'Quad') == 'COS333: A4 @ Quad'
      and day_plan.join_label('COS333', '') == 'COS333:')
g = client.post('/api/groups', json={'label': 'COS333: A4 @ Quad', 'dur_min': 45}).get_json()
names = storage._plan_names(storage.get_conn())
check('a grouping is served the category, title, place and colour its plan line has',
      (g['category'], g['title'], g['loc']) == ('COS333', 'A4', 'Quad')
      and g['color'] == storage._name_color(names[2], 'COS333'), g)
plain = client.post('/api/groups', json={'label': 'Read', 'dur_min': 30}).get_json()
check('...and with no category, the plan\'s neutral grey, not a colour of its own',
      plain['color'] == storage.PLAN_NO_CATEGORY and plain['category'] == '', plain)
g = client.patch(f"/api/groups/{g['id']}", json={'title': 'A5'}).get_json()
check('renaming it keeps its category and its place', g['label'] == 'COS333: A5 @ Quad', g)
gday = '2031-03-04'
r = client.post(f"/api/groups/{g['id']}/place", json={'date': gday, 'start_min': 600}).get_json()
body = storage.get_day_plan(gday)['body']
check('put down, it is the same line in the plan', body.startswith('10-10:45. COS333: A5 @ Quad'), body)
back = client.post('/api/plan-blocks/float', json={'date': gday, 'start': 600, 'label': r['label']}).get_json()
check('taken off again (the undo\'s address), it keeps its place',
      back.get('label') == 'COS333: A5 @ Quad' and back.get('loc') == 'Quad'
      and not storage.get_day_plan(gday)['body'].strip(), back)
for x in (back, plain):
    client.delete(f"/api/groups/{x['id']}")

# ── 10. an empty day offers another day's plan ──
check('a plan as a start keeps blocks and frames, drops tasks, crossed-out lines and gates',
      day_plan.template('8-9. COS333: A4\n  * Finish Q3 [2b]\n~~9-10. Gone~~\n!10-10:10 Photo\n3:45-6. @ STOKES.')
      == '8-9. COS333: A4\n10-10:10 Photo\n3:45-6. @ STOKES.')
t = day_plan.template('~~11-12. Gone~~\n1-2. Lunch')
check('...pinning a time that would read differently without the line before it',
      [(i['start'], i['end']) for i in day_plan.parse(t)['items']] == [(13 * 60, 14 * 60)], t)
storage.set_day_plan('2031-05-06', '9-10. Gym')
storage.set_day_plan('2031-05-11', '8-9. Read\n  * a task')
sg = client.get('/api/day-plan/2031-05-13').get_json()['suggestion']
check('last week\'s plan first', sg and sg['date'] == '2031-05-06' and sg['why'] == 'week'
      and sg['body'] == '9-10. Gym', sg)
sg = client.get('/api/day-plan/2031-05-14').get_json()['suggestion']
check('else the latest plan before the day, without its tasks',
      sg and sg['date'] == '2031-05-11' and sg['why'] == 'latest' and sg['body'] == '8-9. Read', sg)
check('a day with a plan, or nothing earlier, is offered nothing',
      'suggestion' not in client.get('/api/day-plan/2031-05-06').get_json()
      and client.get('/api/day-plan/2000-01-01').get_json()['suggestion'] is None)
check('an offer writes nothing', not storage.get_day_plan('2031-05-13')['body'])
storage.set_day_plan('2031-05-06', '')
storage.set_day_plan('2031-05-11', '')

# ── 11. a block put down beside one of its category nests under it ──
def put_and_take(text, s, e, label, tasks=()):
    out, _ = day_plan.insert_block(text, s, e, label, list(tasks))
    back = out and day_plan.remove_block(out, day_plan.find_block(out, start=s, label=label))[0]
    return out, back

base = '9-11. COS333: A4\n  * Finish Q3 [2b1]\n12-1. Lunch'
out, back = put_and_take(base, 660, 720, 'COS333: A5', [('Read spec', 0x2c)])
check('a lone block of the same category becomes a header over both, tasks going with it',
      out == '9-12. COS333:\n  9-11. A4\n    * Finish Q3 [2b1]\n  11-12. A5\n    * Read spec [2c]\n12-1. Lunch', out)
check('...and taking the new one up folds the header back, exactly', back == base, back)
out, back = put_and_take(base, 480, 540, 'COS333: A3')
check('a block just before it nests first, the header starting with it',
      out == '8-11. COS333:\n  8-9. A3\n  9-11. A4\n    * Finish Q3 [2b1]\n12-1. Lunch' and back == base, out)
hd = '9-11. COS333:\n  9-10. A4\n  10:30-11. A5'
out, back = put_and_take(hd, 600, 630, 'COS333: Ax')
check('a header takes it among its blocks in start order',
      out == '9-11. COS333:\n  9-10. A4\n  10-10:30. Ax\n  10:30-11. A5' and back == hd, out)
lib = '7:30-9. CWR201: Library\n  7:30-7:40. Walk\n  7:40-9. Read'
out, back = put_and_take(lib, 540, 600, 'CWR201: Write')
check('a titled header holding blocks takes it too, and draws back when it leaves',
      out == '7:30-10. CWR201: Library\n  7:30-7:40. Walk\n  7:40-9. Read\n  9-10. Write' and back == lib, out)
low = '1-2. cos333: A4 @ Friend'
out, back = put_and_take(low, 840, 900, 'COS333: A5 @ Lewis')
check('the category matches in any case, and a moved line keeps its times as written',
      '  1-2. A4 @ Friend' in out and back == low, out)
for name, text, s, label in [('another category', '9-11. COS333: A4', 660, 'CWR201: Library'),
                             ('hours apart', '9-11. COS333: A4', 720, 'COS333: A5'),
                             ('a gate', '!9-11. COS333: A4', 660, 'COS333: A5')]:
    out, back = put_and_take(text, s, s + 60, label)
    check(f'beside {name} it stands at the top level',
          all(not i['kids'] for i in day_plan.parse(out)['items']) and back == text, out)

d = '2031-06-03'
storage.set_day_plan(d, '9-11. COS333: A4\n12-1. Lunch')
item = client.post('/api/inbox', json={'content': 'Read spec', 'status': 'active'}).get_json()
grp = client.post('/api/groups', json={'label': 'COS333: A5', 'dur_min': 60}).get_json()
client.post(f"/api/groups/{grp['id']}/tasks", json={'item_id': item['id']})
r = client.post(f"/api/groups/{grp['id']}/place", json={'date': d, 'start_min': 660})
body = storage.get_day_plan(d)['body']
check('a grouping carrying a to-do is put down under its category, the to-do with it',
      r.status_code == 200 and body.startswith('9-12. COS333:\n  9-11. A4\n  11-12. A5\n    * Read spec ['), (r.status_code, body))
storage.set_day_plan(d, '')

# TYPED LINES NEST (2026-12-03, Quentin's instruction): a new line beside
# one of its category nests as a block put down would — through the plan's
# PUT only when its field asks (`nest`), never for an undo's restore.
two = '6-7. Recruiting: #1\n7-8. Recruiting: #2'
check('a typed line beside its category nests under a header over both',
      day_plan.nest_typed(two, '6-7. Recruiting: #1') == '6-8. Recruiting:\n  6-7. #1\n  7-8. #2',
      day_plan.nest_typed(two, '6-7. Recruiting: #1'))
check('a plan nobody touched is left as written', day_plan.nest_typed(two, two) == two)
check('a half-typed line (no title yet) is left alone',
      day_plan.nest_typed('6-7. Recruiting: #1\n7-8. Recruiting:', '6-7. Recruiting: #1')
      == '6-7. Recruiting: #1\n7-8. Recruiting:')
check('a gate never nests', day_plan.nest_typed('6-7. Recruiting: #1\n!7-8. Recruiting: photo', '')
      == '6-7. Recruiting: #1\n!7-8. Recruiting: photo')
three = day_plan.nest_typed('6-7. R: a\n  * one [1a]\n7-8. R: b\n  * ~~two~~ [2b]\n8-9. R: c', '')
check('three in a row nest under one header, tasks (crossed out too) with them',
      three == '6-9. R:\n  6-7. a\n    * one [1a]\n  7-8. b\n    * ~~two~~ [2b]\n  8-9. c', three)
d = '2031-06-04'
r = client.put(f'/api/day-plan/{d}', json={'body': two, 'base': '', 'nest': True}).get_json()
check("the field's PUT nests", r['body'] == '6-8. Recruiting:\n  6-7. #1\n  7-8. #2', r['body'])
r = client.put(f'/api/day-plan/{d}', json={'body': two}).get_json()
check('a PUT without `nest` (an undo) stores the text exactly', r['body'] == two, r['body'])
storage.set_day_plan(d, '')

# A PHOTO GATE GOES TO GROUPINGS (2026-12-03, Quentin's instruction; past
# and open ones too since 2026-12-04), stays a gate there, and goes back as
# one. What the judge does with an opened one is plan_gate_test's.
far = '2031-06-05'
storage.set_day_plan(far, '9-10. COS333: A4\n!11-12. Photo of Q1')
r = client.post('/api/plan-blocks/float', json={'date': far, 'line': 2})
g = r.get_json()
check('a gate before its window moves to groupings, still a gate',
      r.status_code == 200 and g.get('gate') == 1 and storage.get_day_plan(far)['body'] == '9-10. COS333: A4',
      (r.status_code, g))
client.post(f"/api/groups/{g['id']}/place", json={'date': far, 'start_min': 13 * 60})
check('put back down it is a `!` line again',
      storage.get_day_plan(far)['body'] == '9-10. COS333: A4\n!13-14. Photo of Q1', storage.get_day_plan(far)['body'])
storage.set_day_plan(far, '')
now = datetime.now()
today = now.date().isoformat()
m = now.hour * 60 + now.minute
if 30 <= m < 1380:
    storage.set_day_plan(today, f'!{day_plan.clock(m - 20)}-{day_plan.clock(m + 30)}. Photo now')
    r = client.post('/api/plan-blocks/float', json={'date': today, 'line': 1})
    check('inside its window a gate moves to groupings too', r.status_code == 200
          and storage.get_day_plan(today)['body'] == '', r.get_json())
    client.delete(f"/api/groups/{r.get_json()['id']}")

# A PLAN'S NIGHT IS ITS OWN (2026-12-03, Quentin's instruction): lines read
# on past midnight, start there too, and `24` is midnight.
P = day_plan.parse('22-23:30. A\n11:30-12:30. B\n12:30-1. C\n1-2. D')
check('lines starting after midnight are read on, not skipped',
      [(i['start'], i['end']) for i in P['items']] == [(1320, 1410), (1410, 1470), (1470, 1500), (1500, 1560)]
      and not P['skipped'], P)
P = day_plan.parse('23-24. A\n0-1. B\n9-10. C')
check('24 is midnight; past 06:00 the next morning a line is skipped',
      [(i['start'], i['end']) for i in P['items']] == [(1380, 1440), (1440, 1500)] and len(P['skipped']) == 1, P)
check('a night line nests under its category across midnight',
      day_plan.nest_typed('23-24. Night: a\n12-1. Night: b', '23-24. Night: a') == '23-1. Night:\n  23-24. a\n  0-1. b')
n1 = '2031-06-06'
storage.set_day_plan(n1, '22-23. A\n12:30-1:30. Late')
after = (date_cls.fromisoformat(n1) + timedelta(days=1)).isoformat()
own = [(s['start'], s['end']) for s in storage.block_segments_for(n1) if s['label'] == 'Late']
nxt = [(s['start'], s['end']) for s in storage.block_segments_for(after) if s['label'] == 'Late']
check('a line after midnight draws past 24:00 on its day and early on the next',
      own == [(1470, 1530)] and nxt == [(30, 90)], (own, nxt))
storage.set_day_plan(n1, '')

# ── 12. a plan block DROPPED on a block of its category nests there ──
def nest(text, line, start):
    return day_plan.nest_block(text, day_plan.find_block(text, line=line), start)

out, ln, err = nest('9-10. COS333: Lecture\n14-15. COS333: Reading\n  * Ch 3 [1a]', 2, 570)
check('dropped on one of its category, a block nests there at the drop time, tasks with it',
      out == '9-10:30. COS333:\n  9-10. Lecture\n  9:30-10:30. Reading\n    * Ch 3 [1a]' and ln == 3, out)
out, ln, err = nest('9-11. COS333:\n  9-10. Lecture\n  10-11. Lab\n14-16. COS333:\n  14-15. Reading\n  15-16. Notes', 3, 870)
check('a nested block moves to another header, and the one it left folds back',
      out == '9-10. COS333: Lecture\n14-16. COS333:\n  14-15. Reading\n  14:30-15:30. Lab\n  15-16. Notes', out)
for why, text, line in [('another category', '9-10. COS333: Lecture\n14-15. Recruiting: Calls', 2),
                        ('no category', '9-10. COS333: Lecture\n14-15. Reading', 2),
                        ('a photo gate', '9-10. COS333: Lecture\n!14-15. COS333: Photo', 2),
                        ('a block holding blocks', '9-11. COS333:\n  9-10. Lecture\n14-15. COS333: Reading', 1)]:
    out, ln, err = nest(text, line, 570)
    check(f'{why} is refused in words, nothing written', out is None and err, (out, err))

nd = '2031-06-02'
storage.set_day_plan(nd, '9-10. COS333: Lecture\n14-15. COS333: Reading')
r = client.post('/api/plan-blocks/nest', json={'date': nd, 'line': 2, 'start': 570})
j = r.get_json()
check('the route writes it through the plan', r.status_code == 200
      and storage.get_day_plan(nd)['body'] == j['after'] and '  9:30-10:30. Reading' in j['after'], j)
client.put(f'/api/day-plan/{nd}', json={'body': j['before'], 'base': j['after']})
check('...and its undo puts the plan back exactly',
      storage.get_day_plan(nd)['body'] == '9-10. COS333: Lecture\n14-15. COS333: Reading', storage.get_day_plan(nd)['body'])
storage.set_day_plan(nd, '9-10. COS333: Lecture\n14-15. Recruiting: Calls')
r = client.post('/api/plan-blocks/nest', json={'date': nd, 'line': 2, 'start': 570})
check('a refused drop is a 409 with its reason', r.status_code == 409 and r.get_json()['error'] and storage.get_day_plan(nd)['body'].endswith('14-15. Recruiting: Calls'), r.get_json())
check('a malformed drop is a 400', client.post('/api/plan-blocks/nest', json={'date': nd, 'line': '2'}).status_code == 400)
storage.set_day_plan(nd, '')

print()
print(f'{len(fails)} FAILED' if fails else 'All checks passed.')
sys.exit(1 if fails else 0)
