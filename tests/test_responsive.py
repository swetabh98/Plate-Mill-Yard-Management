"""Offline browser layout smoke-test. No Yard backend, no network needed."""
import re
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
raw=(ROOT/'templates/telemetry_dashboard.html').read_text()
content=raw.split('{% block content %}',1)[1].split('{% endblock %}',1)[0]
content=re.sub(r'\{%.*?%\}', '',content,flags=re.S)
css=(ROOT/'static/telemetry.css').read_text()
js=(ROOT/'static/telemetry_dashboard.js').read_text()
mock="""
window.Chart = class Chart {constructor(c,v){this.canvas=c;this.data=v;} destroy(){}};
window.Chart.defaults={font:{}};
window.Chart.registry={getController:()=>false};
window.fetch=async()=>({ok:true,json:async()=>({
 period:'7d',period_label:'2026-10-22 to 2026-10-28 (IST)',
 kpi:{total_active_hours:'3h 12m',total_idle_hours:'40m',avg_daily_session:'1h 3m',most_used_module:'QR Generator',
 total_users:126,users_active_today:2,sessions_today:2,login_events_today:1,idle_active_ratio:'83% active',active_pings_period:42},
 charts:{trend:{'2026-10-27':3600},modules:{'/qr-code-generator':3600},heatmap:[]},
 source:{status:'FRESH',age_seconds:16,last_received_ist:'2026-10-28T08:45:00+05:30',legacy_rows_preserved:140,
 notice:'Legacy unchanged.'},ai_summary:'Example data: estimates only',user_insights:{
 '12':{name:'Example User',top_page:'QR Generator',engagement_score:86,seven_day_active:320,
 seven_day_active_formatted:'0h 5m',legacy_all_time_formatted:'3h 0m',verified_all_time_formatted:'0h 30m',
 legacy_all_time_seconds:10800,verified_all_time_seconds:1800,last_seen:null,sparkline:[.02,.03]}}})});
"""
html=f'''<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><style>
*{{box-sizing:border-box}} body{{margin:0;background:#eff5fc;color:#152238;font-family:Arial,sans-serif}}
#sidebar{{position:fixed;left:0;top:0;bottom:0;width:240px;background:#39597e;color:white;z-index:100;}}
#main{{margin-left:240px;min-width:0}} #marquee{{position:fixed;bottom:0;left:0;right:0;height:36px;background:white;z-index:300}}
:root{{--surface-1:#fff;--surface-2:#f1f4f8;--text-muted:#65748a;--text-base:#152238;--border-color:#dce3ec;--primary-color:#2563eb}}
@media(max-width:1023px){{#sidebar{{display:none}}#main{{margin-left:0}}}}
{css}
</style><script>{mock}</script></head><body><div id="sidebar">NAV</div><main id="main">{content}</main>
<div id="marquee">YARD MARQUEE</div><script>{js}</script></body></html>'''
path=ROOT/'tests'/'layout_harness.html'
path.write_text(html)
with sync_playwright() as pw:
    browser=pw.chromium.launch(headless=True,executable_path='/usr/bin/chromium',args=['--no-sandbox'])
    for w,h in [(390,844),(768,1024),(1366,768),(1920,1080),(3840,2160)]:
        page=browser.new_page(viewport={'width':w,'height':h})
        errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto('about:blank'); page.set_content(html)
        page.wait_for_timeout(100)
        dims=page.evaluate('''() => {const app=document.querySelector('.telemetry-container').getBoundingClientRect();
          const charts=[...document.querySelectorAll('.chart-card')].map(x=>x.getBoundingClientRect());
          const nav=document.querySelector('#sidebar').getBoundingClientRect();
          return {appX:app.x,appRight:app.right,navRight:nav.right, chartsOutside:charts.filter(x=>x.right>innerWidth+2).length,
          value:document.querySelector('#kpi-active').textContent}}
        ''')
        assert not errors,(w,errors)
        assert dims['value']=='3h 12m',(w,dims)
        assert dims['appRight']<=w+2,(w,dims)
        assert not dims['chartsOutside'],(w,dims)
        if w>1023: assert dims['appX']>=dims['navRight']-2,(w,dims)
        print(f'PASS viewport {w}x{h}: card bounds and sidebar clearance')
        page.close()
    browser.close()
