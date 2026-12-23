"""Offline-only structural and API contract checks. No database or server access."""
from pathlib import Path
import importlib.util
import sys
import types
from datetime import date
from contextlib import contextmanager
from jinja2 import Environment, FileSystemLoader, DictLoader, ChoiceLoader

ROOT=Path(__file__).resolve().parents[1]

# Test the real register module without importing/running app.py.
flask=types.ModuleType('flask')
flask.request=types.SimpleNamespace(args={})
flask.jsonify=lambda x:x
flask.render_template=lambda *args,**kw:args
flask.abort=lambda code: (_ for _ in ()).throw(RuntimeError(code))
flask.send_file=lambda file,**kw:types.SimpleNamespace(file=file,call_on_close=lambda fn:None,kw=kw)
flask.stream_with_context=lambda x:x
flask.Response=lambda *args,**kw:(args,kw)
sys.modules['flask']=flask
spec=importlib.util.spec_from_file_location('tx_module',ROOT/'yard_transactions.py')
mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)

class Rows:
    def __init__(self, rows):self.rows=rows
    def scalar(self):return self.rows[0] if self.rows else None
    def scalar_one(self):return self.scalar()
    def mappings(self):return self
    def first(self):return self.rows[0] if self.rows else None
    def all(self):return self.rows
    def __iter__(self):return iter(self.rows)
class Engine:
    @contextmanager
    def begin(self):yield self
    @contextmanager
    def connect(self):yield self
class App:
    def __init__(self):self.endpoints={}
    def get(self,route):
        def decorator(fn):self.endpoints[route]=fn;return fn
        return decorator
calls=[]
def _exec(con,sql,pa=None):
    calls.append((sql,dict(pa or {})))
    if 'SELECT (NOW() AT TIME ZONE' in sql:return Rows([date(2026,10,28)])
    if 'CREATE INDEX ' in sql:return Rows([])
    if 'SELECT COUNT(*) FROM annotated' in sql:return Rows([117])
    if 'FROM annotated WHERE' in sql and 'GROUP BY' not in sql:
        if 'SELECT id, item_type' in sql:return Rows([])
    if 'SELECT COUNT(*) AS event_count' in sql:return Rows([{'event_count':0, 'distinct_materials':0,'added_events':0,'added_materials':0,'added_weight':None, 'moved_events':0,'moved_materials':0,'moved_handling_weight':None,'source_bins':0,'destination_bins':0,'missing_weights':0,'movements_needing_review':0}])
    if 'SELECT SUM(max_weight)' in sql:return Rows([None])
    return Rows([])
app=App()
mod.register_transaction_routes(app,{'engine':Engine(),'_exec':_exec,'canon_bin':lambda v:v,'to_iso_utc_z':lambda x:x,'_ISO_FMT_Z':'%Y-%m-%dT%H:%M:%SZ'})
assert '/api/transactions' in app.endpoints
assert '/api/transactions/v2' in app.endpoints
assert '/api/transactions/v2/summary' in app.endpoints
assert '/api/transactions/v2/history' in app.endpoints
assert '/api/transactions/v2/export' in app.endpoints

flask.request.args={'period':'today','item_type':'plate','page':'1','page_size':'50'}
result=app.endpoints['/api/transactions/v2']()
assert result['total']==117 and result['pages']==3
assert any(pa.get('start_utc')=='2026-10-27T18:30:00Z' and pa.get('end_utc')=='2026-10-28T18:30:00Z' for _,pa in calls)
assert any('ORDER BY timestamp DESC' in sql for sql,pa in calls)
flask.request.args={'period':'custom','start':'2026-10-27','end':'2026-10-28','item_type':'plate','category':'moved'}
result=app.endpoints['/api/transactions/v2/summary']()
assert result['filters']['start']=='2026-10-27'
assert any(pa.get('start_utc')=='2026-10-26T18:30:00Z' and pa.get('end_utc')=='2026-10-28T18:30:00Z' for _,pa in calls)
flask.request.args={'period':'custom','start':'2026-10-29','end':'2026-10-27'}
result=app.endpoints['/api/transactions/v2']()
assert result[1]==400

# Exercise the Excel creation path using the no-record database stub.
flask.request.args={'period':'today','item_type':'plate'}
excel_response=app.endpoints['/api/transactions/v2/export']()
assert excel_response.kw['download_name'].endswith('.xlsx')
from openpyxl import load_workbook
excel_response.file.seek(0)
wb=load_workbook(excel_response.file, read_only=True)
assert wb.active.cell(1,1).value=='When (UTC)'
wb.close();excel_response.file.close()

# Check original app is changed at only one line from the upload.
original=(Path('/mnt/data')/'app(20261028-113242).py').read_text()
replacement=(ROOT/'app.py').read_text()
import difflib
changes=list(difflib.unified_diff(original.splitlines(),replacement.splitlines()))
assert len([line for line in changes if line.startswith('+') and not line.startswith('+++')])==1, changes
assert len([line for line in changes if line.startswith('-') and not line.startswith('---')])==1, changes
assert 'ev_iso = now_iso' in replacement

# Jinja page compiles and references only the dedicated assets.
loader=ChoiceLoader([FileSystemLoader(str(ROOT/'templates')),DictLoader({'base.html':'{% block extra_head %}{% endblock %}<main>{% block content %}{% endblock %}</main>{% block extra_scripts %}{% endblock %}'})])
env=Environment(loader=loader)
page=env.get_template('transactions.html').render(url_for=lambda *a,**kw:'/static/'+kw.get('filename',''))
for ident in ('txrRows','txrDialog','txrSearch','txrInsights','txrExport'):
    assert f'id="{ident}"' in page
assert '/static/transactions.js' in page and '/static/transactions.css' in page
assert 'style.css' not in page

print('PASS: backend routes, old endpoint compatibility, IST midnight boundaries, filters, single-line app patch, Jinja markup')
