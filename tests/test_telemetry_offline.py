"""Offline unit tests. Does not connect to PostgreSQL or the Yard server."""
from __future__ import annotations
import importlib.util
import sys
import types
from datetime import datetime, timezone, timedelta
from pathlib import Path

# These simple stubs let the pure telemetry validation functions be exercised
# without needing Flask installed on the packaging machine.
flask = types.ModuleType('flask')
for key in ['Blueprint','abort','jsonify','render_template','request','session']:
    setattr(flask, key, lambda *a, **k: None)
sys.modules.setdefault('flask', flask)
ROOT = Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('yard_telemetry_v2', ROOT/'telemetry.py')
mod=importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def event(now, **changes):
    payload={
        'version':2,'eventId':'a'*32,'tabId':'b'*32,'path':'/dashboard',
        'intervalStart':(now-timedelta(seconds=30)).isoformat(),
        'intervalEnd':now.isoformat(),'activeSeconds':20,'idleSeconds':10
    }
    payload.update(changes)
    return payload


def test_normal_valid():
    now=datetime(2026,10,28,5,0,tzinfo=timezone.utc)
    assert mod.parse_sample(event(now),now=now)['active_seconds']==20


def test_reject_unbounded_sample():
    now=datetime(2026,10,28,5,0,tzinfo=timezone.utc)
    for change in [{'activeSeconds':60},{'activeSeconds':-1},{'idleSeconds':float('nan')},
                   {'path':'//evil'},{'eventId':'invalid'},
                   {'intervalStart':(now-timedelta(minutes=5)).isoformat()}]:
        try:mod.parse_sample(event(now,**change),now=now)
        except ValueError:pass
        else:raise AssertionError('accepted invalid sample '+repr(change))


def test_seven_days_start_in_ist():
    now=datetime(2026,10,27,18,40,tzinfo=timezone.utc) # 28 Oct 00:10 IST
    _, sd,ed,s,e=mod.period_bounds('7d',now=now)
    assert sd.isoformat()=='2026-10-22' and ed.isoformat()=='2026-10-28'
    assert s.isoformat()=='2026-10-21T18:30:00+00:00'
    assert e.isoformat()=='2026-10-28T18:30:00+00:00'


def test_unique_users_separated_by_id():
    rows=[{'user_id':11,'user_name':'Same Name','page_route':'/dashboard','day_ist':'2026-10-28',
           'hour_ist':'12','weekday_ist':'Wednesday','active_seconds':20,'idle_seconds':10,
           'last_seen':datetime(2026,10,28,6,30,tzinfo=timezone.utc)},
          {'user_id':12,'user_name':'Same Name','page_route':'/dispatch','day_ist':'2026-10-28',
           'hour_ist':'13','weekday_ist':'Wednesday','active_seconds':15,'idle_seconds':10,
           'last_seen':datetime(2026,10,28,7,30,tzinfo=timezone.utc)}]
    result=mod._summary_from_rows(rows, [],0,datetime(2026,10,28).date(),datetime(2026,10,28).date(),
                                  'today','All',2,2,None,2,1)
    assert set(result['user_insights'])=={'11','12'}
    assert len(result['charts']['trend'])==1
    assert result['kpi']['sessions_today']==2


if __name__=='__main__':
    for name,func in list(globals().items()):
        if name.startswith('test_') and callable(func):func();print('PASS',name)
