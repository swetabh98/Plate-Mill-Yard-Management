"""Offline Chromium UI tests with mocked API; no requests to production."""
from pathlib import Path
from playwright.sync_api import sync_playwright
from jinja2 import Environment,FileSystemLoader,DictLoader,ChoiceLoader
ROOT=Path(__file__).resolve().parents[1]
loader=ChoiceLoader([FileSystemLoader(str(ROOT/'templates')),DictLoader({'base.html':'{% block extra_head %}{% endblock %}<main style="max-width:100%;padding:16px">{% block content %}{% endblock %}</main>{% block extra_scripts %}{% endblock %}'})])
html=Environment(loader=loader).get_template('transactions.html').render(url_for=lambda *a,**kw:'/static/'+kw.get('filename',''))
# Scripts are manually injected after the mocked fetch is installed.
html=html.replace('<script src="/static/transactions.js" defer></script>','')
css=(ROOT/'static/transactions.css').read_text()
js=(ROOT/'static/transactions.js').read_text()
mock=r'''window.fetch=async(url)=>{
 let s=String(url),q=new URL(s,'http://localhost/').searchParams;
 let example={id:'tx-1',item_type:'Plate',item_id:'3619033CCA',category:'moved',action:'moved',timestamp:'2026-10-28T05:40:00Z',source_bin:'AC45B',dest_bin:'EF38F',weight:12.50,customer:'TATA INTERNATIONAL WEST ASIA DMCC',so_no:'6005019123',so_item:'10',material_status_at_event:'Finished Status',operator:'yard_operator',status:'FG'};
 let obj=s.includes('/summary')?{event_count:117,distinct_materials:60,added_events:40,added_materials:37,added_weight:500.321,moved_events:45,moved_materials:32,moved_handling_weight:780.025,unique_moved_weight:600,source_bins:13,destination_bins:14,missing_weights:4,movements_needing_review:3,last_movement:example,filters:{start:'2026-10-28',end:'2026-10-28',today:'2026-10-28'}}: s.includes('/insights')?{routes:[],rehandled:[],operators:[]}:s.includes('/detail/')?{...example,before_snapshot:{bin:'AC45B'},after_snapshot:{bin:'EF38F'}}:s.includes('/history')?{rows:[example],truncated:false}: {total:117,page:1,page_size:50,pages:3,rows:[example]};
 return new Response(JSON.stringify(obj),{status:200,headers:{'Content-Type':'application/json'}});
}'''
with sync_playwright() as p:
 b=p.chromium.launch(headless=True,executable_path='/usr/bin/chromium',args=['--no-sandbox'])
 for width,height in [(390,844),(768,1024),(1366,768),(1920,1080),(3840,2160)]:
  page=b.new_page(viewport={'width':width,'height':height})
  page.set_content(html)
  page.add_style_tag(content=css)
  page.evaluate(mock)
  page.add_script_tag(content=js)
  page.wait_for_function("document.getElementById('txrEvents').textContent==='117'",timeout=10000)
  assert page.locator('#txrRows tr').count()==1
  assert 'AC45B' in page.locator('#txrRows').inner_text()
  dims=page.evaluate('''() => {let r=document.querySelector('.txr').getBoundingClientRect();return {left:r.left,right:r.right,viewport:innerWidth,doc:document.documentElement.scrollWidth}}''')
  assert dims['left']>=-1 and dims['right']<=width+1,(width,dims)
  page.get_by_role('button',name='Journey').click()
  assert page.locator('#txrDialog').evaluate('(e)=>e.open')
  dlg=page.locator('#txrDialog').bounding_box()
  assert dlg['x']>=0 and dlg['x']+dlg['width']<=width+2,(width,dlg)
  page.locator('#txrDialogClose').click()
  assert not page.locator('#txrDialog').evaluate('(e)=>e.open')
  print('PASS width',width,'register and dialog in viewport')
  page.close()
 b.close()
