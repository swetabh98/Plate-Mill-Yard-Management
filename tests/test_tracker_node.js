// Safe Node VM smoke test. Does not contact any real server.
const fs=require('fs');
const vm=require('vm');
const assert=require('assert');
const source=fs.readFileSync(__dirname+'/../static/telemetry_tracker.js','utf8');
const storage=()=>{const obj={};return {getItem:k=>obj[k]||null,setItem:(k,v)=>{obj[k]=v;},removeItem:k=>{delete obj[k];}}};
let ms=0; let intervalFn=null;
const requests=[];
const w={addEventListener(){},setInterval(fn){intervalFn=fn;}};
const doc={visibilityState:'visible',hasFocus(){return true;},addEventListener(){}};
const ctx={
 window:w,document:doc,
 location:{pathname:'/qr-code-generator'},
 localStorage:storage(),sessionStorage:storage(),
 navigator:{onLine:true},
 performance:{now:()=>ms},
 Date,console,Blob,
 fetch:async(url,opts)=>{requests.push({url,payload:JSON.parse(opts.body)});return {ok:true,status:200,json:async()=>({status:'ok',accepted:true})}},
};
vm.runInNewContext(source,ctx,{filename:'telemetry_tracker.js'});
assert.ok(intervalFn);
(async()=>{
 for(let i=0;i<35;i++){ms+=1000;intervalFn();}
 await new Promise(resolve=>setImmediate(resolve));
 assert.ok(requests.length,'tracker should send a sample');
 const p=requests[0].payload;
 assert.equal(p.version,2);
 assert.equal(p.timeBasis,'server-receipt-v1');
 assert.equal(p.sequence,1);
 assert.equal(p.path,'/qr-code-generator');
 assert.ok(p.activeSeconds>0);
 assert.ok(!('intervalStart' in p));
 assert.ok(!('intervalEnd' in p));
 assert.ok(!('queuedAtMono' in p));
 assert.ok(p.ageSeconds>=0);
 assert.equal(w.__yardTelemetryV2Status.lastHttpStatus,200);
 console.log('Tracker Node smoke test: PASS; event durations require no wall-clock timestamps');
})().catch(e=>{console.error(e);process.exitCode=1;});
