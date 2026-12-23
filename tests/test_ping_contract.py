"""Offline Flask-route contract exercise with a fake PostgreSQL connection."""
import sys
import types
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
fs=types.ModuleType('flask')
for k in ('Blueprint','abort','jsonify','render_template','request','session'):
    setattr(fs,k,object())
sa=types.ModuleType('sqlalchemy');sa.text=lambda x:x
sys.modules.setdefault('flask',fs);sys.modules.setdefault('sqlalchemy',sa)
import telemetry

class BP:
    routes={}
    def __init__(self,*args): self.routes={}
    def post(self,path):
        def decorator(f): self.routes[path]=f; return f
        return decorator
    def get(self,path):
        def decorator(f): self.routes[path]=f; return f
        return decorator

class Response:
    def __init__(self,value): self.value=value
    def scalar_one(self): return self.value
    def scalar_one_or_none(self): return self.value

class FakeConnection:
    def __init__(self,engine):self.engine=engine
    def execute(self,query,params=None):
        q=str(query)
        if 'pg_advisory_xact_lock' in q: return Response(None)
        if 'clock_timestamp()' in q: return Response(self.engine.now)
        if 'WHERE event_id=:event_id' in q:
            return Response(1 if params['event_id'] in self.engine.events else None)
        if 'AND GREATEST(interval_start' in q:
            for x in self.engine.events.values():
                if x['user_id'] != params['user_id']:continue
                overlap=min(x['interval_end'],params['interval_end'])-max(x['interval_start'],params['interval_start'])
                if overlap.total_seconds()>2:return Response(1)
            return Response(None)
        if 'INSERT INTO public.telemetry_events_v2' in q:
            self.engine.events[params['event_id']]=dict(params)
            return Response(params['event_id'])
        raise ValueError('Unexpected SQL: '+q[:150])

class FakeEngine:
    def __init__(self):self.now=datetime(2026,10,28,12,0,tzinfo=timezone.utc);self.events={}
    @contextmanager
    def begin(self):yield FakeConnection(self)

class App:
    def register_blueprint(self,bp):self.bp=bp

class Request:
    def __init__(self,value):self.value=value
    def get_json(self,silent=True):return self.value

class RouteTests(unittest.TestCase):
    def test_insert_deduplicate_and_suppress_overlap(self):
        engine=FakeEngine();app=App()
        original=(telemetry._schema,telemetry.Blueprint,telemetry.jsonify,telemetry.request,telemetry.session)
        try:
            telemetry._schema=lambda e:None
            telemetry.Blueprint=BP
            telemetry.jsonify=lambda **kwargs:kwargs
            telemetry.session={'user_id':17,'user_name':'Test User','is_admin':True}
            telemetry.register_telemetry_routes(app,engine)
            ping=app.bp.routes['/api/telemetry/ping']
            p=dict(version=2,timeBasis='server-receipt-v1',eventId='a'*32,tabId='b'*32,
                   sequence=1,path='/qr-code-generator',activeSeconds=19,idleSeconds=11,ageSeconds=0.1)
            telemetry.request=Request(p)
            r=ping()
            self.assertTrue(r['accepted'])
            self.assertEqual(len(engine.events),1)
            stored=next(iter(engine.events.values()))
            self.assertEqual((stored['interval_end']-stored['interval_start']).total_seconds(),30)
            self.assertEqual(stored['interval_end'],engine.now.replace(microsecond=0)-__import__('datetime').timedelta(milliseconds=100))
            self.assertTrue(ping()['duplicate'])
            self.assertEqual(len(engine.events),1)
            telemetry.request=Request(dict(p,eventId='c'*32,sequence=2))
            self.assertTrue(ping()['overlap_suppressed'])
            self.assertEqual(len(engine.events),1)
        finally:
            telemetry._schema,telemetry.Blueprint,telemetry.jsonify,telemetry.request,telemetry.session=original
if __name__=='__main__':unittest.main(verbosity=2)
