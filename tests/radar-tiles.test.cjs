const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const source=fs.readFileSync(__dirname+'/../js/radar-tiles.js','utf8');
function harness(){
 const record={source:'fi',station:'fi',time:1000,path:'data/radar-tiles/fi-1000-0123456789ab',bounds:[[-20,-20],[20,20]],min_zoom:3,max_zoom:7,tiles:{3:['3/3','3/4','4/3','4/4']}};
 const calls=[],view={getSouth:()=>0,getWest:()=>0,getNorth:()=>10,getEast:()=>10};
 const c={Map,Set,Promise,Date,Math,Number,Object,Array,AbortController,setTimeout,clearTimeout,console:{warn(){}},performance,
 map:{getZoom:()=>3,getBounds:()=>view},document:{createElement:()=>({width:0,height:0,dataset:{},getContext:()=>({drawImage(image){assert.equal(image.kind,'decoded-image');}})})},
 fetch:async()=>({ok:true,json:async()=>({version:1,frames:[record]})}),loadRadarNativeImage:async url=>{calls.push(url);return {image:{kind:'decoded-image'},width:256,height:256};}};
 vm.createContext(c);vm.runInContext(source,c);return {c,record,calls,view};
}
test('prepared radar loads only published visible tiles and reuses ready frames',async()=>{
 const {c,calls}=harness();const frame=await vm.runInContext("preparedRadarFrame('fi',1000)",c);
 assert(frame.prepared);assert.equal(frame.time,1000);assert.equal(calls.length,1);assert(calls[0].endsWith('/3/4/3.png'));
 assert.equal(await vm.runInContext("preparedRadarFrame('fi',1000)",c),frame);assert.equal(calls.length,1);
});
test('future, stale, missing and close zoom frames fall back to native radar',async()=>{
 const {c}=harness();assert.equal(await vm.runInContext("preparedRadarFrame('fi',999)",c),null);
 assert.equal(await vm.runInContext("preparedRadarFrame('fi',1901)",c),null);
 c.map.getZoom=()=>8;assert.equal(await vm.runInContext("preparedRadarFrame('fi',1000)",c),null);
 c.map.getZoom=()=>3;c.loadRadarNativeImage=async()=>{throw Error('missing tile')};
 assert.equal(await vm.runInContext("preparedRadarFrame('fi',1000)",c),null);
});
test('dry published scans succeed without requests and unsafe paths are rejected',async()=>{
 const {c,record,calls}=harness();record.tiles={3:[]};const frame=await vm.runInContext("preparedRadarFrame('fi',1000)",c);assert(frame.prepared);assert.equal(calls.length,0);
 c.bad={...record,path:'https://tracking.example/fi-1000-0123456789ab'};assert.equal(vm.runInContext('validPreparedRadarFrame(bad)',c),false);
 c.bad={...record,tiles:{3:['8/3']}};assert.equal(vm.runInContext('validPreparedRadarFrame(bad)',c),false);
});
test('panning prepares a different viewport while keeping cached earlier views',async()=>{
 const {c,view}=harness();const first=await vm.runInContext("preparedRadarFrame('fi',1000)",c);
 view.getWest=()=>-10;view.getEast=()=>0;const second=await vm.runInContext("preparedRadarFrame('fi',1000)",c);
 assert.notEqual(first.url,second.url);assert.equal(first.canvas.width,256);assert.equal(second.canvas.width,256);
});
test('mobile overview mosaics stay within four MiB per source',async()=>{
 const {c,record,view}=harness();c.radarLightMode=()=>true;c.map.getZoom=()=>7;
 record.bounds=[[45,-30],[75,40]];record.tiles={3:[],4:[],5:[],6:[],7:[]};
 view.getWest=()=>-15;view.getEast=()=>15;view.getSouth=()=>50;view.getNorth=()=>70;
 const frame=await vm.runInContext("preparedRadarFrame('fi',1000)",c);
 assert(frame);assert(frame.canvas.width*frame.canvas.height*4<=4*1024*1024);
});
test('zooming during a tile download releases the unfinished mosaic and cannot cache it',async()=>{
 const {c,view}=harness();let finish;c.loadRadarNativeImage=()=>new Promise(resolve=>{finish=resolve});
 const promise=vm.runInContext("preparedRadarFrame('fi',1000)",c);await new Promise(resolve=>setImmediate(resolve));
 view.getWest=()=>-10;finish({image:{kind:'decoded-image'}});
 assert.equal(await promise,null);assert.equal(vm.runInContext('preparedRadarFrames.size',c),0);
});
test('archive tiles render through the existing viewport queue and release decoded images',async()=>{
 const {c,record,calls}=harness();let decoded=0,closed=0;
 c.validRadarArchive=()=>true;record.archive={version:1,path:record.path+'.bin'};
 c.acquireRadarArchiveTile=async()=>{decoded++;return {image:{kind:'decoded-image'},release(){closed++;}};};
 const frame=await vm.runInContext("preparedRadarFrame('fi',1000)",c);
 assert(frame.prepared);assert.equal(decoded,1);assert.equal(closed,1);assert.equal(calls.length,0);
});

test('Estonian cached tiles using old fixed boundaries are rejected',()=>{
 const {c,record}=harness();
 c.ee={...record,source:'ee',station:'ee',path:'data/radar-tiles/ee-1000-0123456789ab',style_version:2};
 assert.equal(vm.runInContext('validPreparedRadarFrame(ee)',c),false);
 c.ee.style_version=3;
 assert.equal(vm.runInContext('validPreparedRadarFrame(ee)',c),true);
});
test('Estonian browser uses per-file extent and rejects invalid projection',()=>{
 const c={Map,Set,ArrayBuffer,Uint8Array,TextDecoder};
 vm.createContext(c);
 vm.runInContext(fs.readFileSync(__dirname+'/../js/radar.js','utf8'),c);
 const attrs={projdef:'+proj=merc +a=6371000 +lon_0=25',LL_lat:55.5,LL_lon:17,UR_lat:62,UR_lon:30.5};
 c.attrs=Object.fromEntries(Object.entries(attrs).map(([k,value])=>[k,{value}]));
 assert.equal(JSON.stringify(vm.runInContext('kaiaRadarBounds(attrs)',c)),JSON.stringify([[55.5,17],[62,30.5]]));
 c.attrs.projdef.value='+proj=stere';
 assert.throws(()=>vm.runInContext('kaiaRadarBounds(attrs)',c),/Unsupported/);
 c.attrs.projdef.value='+proj=merc';delete c.attrs.LL_lat;
 assert.throws(()=>vm.runInContext('kaiaRadarBounds(attrs)',c),/Invalid/);
});

test('new Iceland radar stations from official archive survive live relay merge',()=>{
 const c={Map,Set,URL,Date,map:{on(){}}};vm.createContext(c);
 vm.runInContext(fs.readFileSync(__dirname+'/../js/nordic-radar.js','utf8'),c);
 c.live=[{station:'iskef',time:1000,source_url:'old'}];
 c.archive=[{station:'isnew1',time:1000,source_url:'new',format:'png'}];
 const result=vm.runInContext('preparedIcelandRadar(live,archive)',c);
 assert.equal(result.length,2);
 assert.equal(result[1].station,'isnew1');
});

test('Latvian RIX images use Riga time and allow only known paths',()=>{
 const context={};
 vm.runInNewContext(fs.readFileSync(__dirname+'/../js/radar-history.js','utf8'),context);
 const name='Latvija/Latvija_satelits/png/online/RIX/RIX_250.sri/LATVIJA_202612311030_RADARS.png';
 const now=Date.parse('2026-12-31T08:30:00Z')/1000;
 const rows=context.parseLvRadarRecords([{name},name.replace('RIX/','../')],now);
 assert.equal(rows.length,1);
 assert.equal(rows[0].time,now);
 assert.equal(rows[0].url,'https://videscentrs.lvgmc.lv/kartes-images/'+name);
});

test('archive ages use scan time and Iceland counts stations at that scan even if stale',async()=>{
 const now=Math.floor(Date.now()/1000);
 const context={window:{},fetch:async()=>({ok:true,text:async()=>'{}'}),radarTileRun:now-1200,nordicRadarRun:now-1600,
   loadPreparedRadarManifest:async()=>[{source:'ee',time:now-1800,geometry:{method:'official-grid'}}],
   cachedNordicRadar:async()=>['isbjo','isska','isx1'].map(station=>({station,source:'is',time:now-2040}))};
 const dashboard=fs.readFileSync(__dirname+'/../js/data-freshness.js','utf8');
 vm.runInNewContext(dashboard.replace('  install();','  window.collect=collectRows; window.render=rowHtml;'),context);
 const rows=await context.window.collect();
 const ee=rows.find(r=>r.name==='Radar archive · Estonia');
 assert.equal(ee.time,now-1800);
 assert.match(ee.detail,/Archive run 20 min ago/);
 const iceland=rows.find(r=>r.name==='Radar archive · Iceland');
 assert.match(iceland.detail,/3 stations at latest scan/);
 assert.match(context.window.render(iceland),/freshness-row bad/);
});
