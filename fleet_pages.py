"""Web pages served by the router: the dashboard and the chat page."""

DASHBOARD = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fleet</title>
<style>
 body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#0f1115;color:#e6e6e6;margin:0;padding:20px}
 h1{font-size:20px;margin:0 0 4px} .sub{color:#8b93a1;font-size:13px;margin-bottom:18px}
 .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:14px}
 .card{background:#181b22;border:1px solid #262b35;border-radius:10px;padding:14px}
 .top{display:flex;justify-content:space-between;align-items:center}
 .name{font-weight:600;font-size:15px} .meta{color:#8b93a1;font-size:12px;margin:2px 0 10px}
 .pill{font-size:11px;padding:3px 8px;border-radius:99px;font-weight:600}
 .ready{background:#1d3b2a;color:#5fd38d}.serving{background:#1d2f45;color:#6cb6ff}
 .owner{background:#3d3220;color:#f0b65a}.down{background:#3d1f22;color:#ff7b7b}
 .starting{background:#2d2a45;color:#b9a6ff} .chip{display:inline-block;font-size:11px;padding:2px 7px;margin:1px 2px;border-radius:6px;background:#262b35}
 .chip.run{background:#1d3b2a;color:#5fd38d}.chip.wait{background:#2d2a45;color:#b9a6ff}
 .join{background:#1f2433;border:1px solid #6cb6ff;border-radius:10px;padding:14px 16px;margin:0 0 12px;display:flex;flex-wrap:wrap;gap:14px;align-items:center}
 .join .who{flex:1 1 260px} .join .who b{font-size:15px} .join .code{font:600 26px ui-monospace,Menlo,monospace;letter-spacing:4px;color:#6cb6ff}
 .join select,.join button{font:inherit;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:8px;padding:7px 10px}
 .join button.ok{background:#2f6db5;border-color:#2f6db5;font-weight:600} .join button.no{background:none}
 .dev select,.dev button{font:inherit;font-size:12px;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:7px;padding:5px 9px}
 .dev button.ok{background:#2f6db5;border-color:#2f6db5;font-weight:600}
 .others{margin-top:8px;font-size:12px;color:#8b93a1} .others span{display:inline-block;background:#181b22;border:1px solid #262b35;border-radius:6px;padding:2px 7px;margin:2px}
 .row{display:flex;justify-content:space-between;font-size:13px;padding:3px 0;border-top:1px solid #222733}
 .row span:first-child{color:#8b93a1}
 .slots{display:flex;gap:4px;margin:8px 0}.slot{flex:1;height:8px;border-radius:3px;background:#262b35}
 .slot.on{background:#6cb6ff}
 .bars{display:flex;gap:6px;align-items:flex-end;height:46px;margin-top:24px}
 .keyrow{display:flex;gap:8px;align-items:center;margin:0 0 16px;font-size:13px;color:#8b93a1}
 .keyrow input{flex:0 1 340px;background:#181b22;border:1px solid #2c3240;color:#e6e6e6;border-radius:8px;padding:6px 10px;font:inherit}
 table{width:100%;border-collapse:collapse;font-size:13px;background:#181b22;border:1px solid #262b35;border-radius:10px;overflow:hidden}
 th,td{text-align:left;padding:8px 12px;border-top:1px solid #222733} th{color:#8b93a1;font-weight:500;border-top:none}
 .meter{height:6px;background:#262b35;border-radius:3px;min-width:80px}.meter div{height:6px;border-radius:3px;background:#5fd38d}
 .meter div.hi{background:#f0b65a}.meter div.full{background:#ff7b7b}
 .bar{flex:1;background:#2f6db5;border-radius:3px 3px 0 0;position:relative}
 .bar i{position:absolute;bottom:-16px;left:0;right:0;text-align:center;font-size:10px;color:#8b93a1;font-style:normal}
 .bar b{position:absolute;top:-15px;left:0;right:0;text-align:center;font-size:10px;font-weight:500}
 .warn{color:#f0b65a} h2{font-size:15px;margin:24px 0 8px}
 .log{background:#181b22;border:1px solid #262b35;border-radius:10px;padding:10px 14px;font:12px ui-monospace,Menlo,monospace;max-height:300px;overflow:auto}
 .log div{padding:2px 0;color:#c9ced8}
</style></head><body>
<h1>AI fleet</h1><div class="sub">Live view of every machine &middot; refreshes every second &middot; <a href="/chat" style="color:#6cb6ff">open chat</a></div>
<div class="keyrow">API key <input id="key" type="password" placeholder="sk-fleet-... (to see usage)"></div>
<div id="pending"></div>
<div id="access"></div>
<div id="devwrap" style="display:none"><h2>Devices on the network</h2><div id="devices"></div>
<h2 style="display:flex;gap:10px;align-items:center">Everything on this Wi-Fi <button id="rescan" onclick="netScan(true)" style="font:inherit;font-size:12px;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:7px;padding:4px 9px">Scan again</button></h2>
<div class="sub" id="netinfo" style="margin-bottom:8px"></div><div id="net"></div></div>
<div id="gate" class="sub" style="font-size:14px">Paste an API key with the <b>viewer</b> role or higher to see the fleet.</div>
<div id="slo"></div>
<h2>Deployments</h2><div id="deps" class="sub">-</div>
<h2>Machines and model placement</h2><div id="machines" class="sub">No agents connected yet.</div>
<div id="keyswrap" style="display:none"><h2>People and keys</h2>
<div class="sub" style="margin-bottom:8px">Phones and laptops on the office Wi-Fi can ask for access themselves: open
<b id="chaturl"></b> on the device and tap <b>Request access</b>. Their request appears at the top of this page.</div>
<div class="dev" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
 <input id="nk-name" placeholder="name (person or app)" style="font:inherit;font-size:12px;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:7px;padding:5px 9px">
 <select id="nk-role"><option value="user">user: chat and API</option><option value="viewer">viewer: also sees this dashboard</option>
  <option value="operator">operator: also drains machines</option><option value="admin">admin: everything</option></select>
 <input id="nk-limit" placeholder="daily token limit (empty = none)" style="font:inherit;font-size:12px;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:7px;padding:5px 9px;width:210px">
 <button class="ok" onclick="newKey()">Create key</button></div>
<div id="newkey"></div><div id="keys"></div></div>
<h2>Models running</h2>
<div class="grid" id="grid"></div>
<h2>Usage today</h2><div id="usage" class="sub">Enter an API key above to see usage.</div>
<h2>Events</h2><div class="log" id="log"></div>
<script>
const keyBox=document.getElementById('key');
function getKey(){try{return localStorage.getItem('fleetKey')||'';}catch(e){return '';}}
keyBox.value=getKey();
keyBox.onchange=()=>{try{localStorage.setItem('fleetKey',keyBox.value.trim());}catch(e){}};
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
async function usage(){
  const k=keyBox.value.trim(), box=document.getElementById('usage');
  if(!k){box.className='sub';box.textContent='Enter an API key above to see usage.';return;}
  const r=await fetch('/usage',{headers:{Authorization:'Bearer '+k}});
  if(!r.ok){box.className='sub';box.textContent='That key was not accepted.';return;}
  const u=await r.json(); box.className='';
  box.innerHTML='<table><tr><th>Key</th><th>Team</th><th>Requests</th><th>Tokens</th><th>Daily limit</th><th></th></tr>'+
    u.rows.map(x=>{const p=x.daily_limit?Math.min(100,100*x.tokens/x.daily_limit):0;
      const c=p>=100?'full':p>=80?'hi':'';
      return `<tr><td>${esc(x.name)}${x.admin?' (admin)':''}</td><td>${esc(x.team)}</td><td>${x.requests}</td><td>${x.tokens.toLocaleString()}</td>
      <td>${x.daily_limit?x.daily_limit.toLocaleString():'none'}</td>
      <td>${x.daily_limit?`<div class="meter"><div class="${c}" style="width:${p}%"></div></div>`:''}</td></tr>`;}).join('')+'</table>';
}
const cls={ready:'ready',serving:'serving','owner active':'owner','agent silent':'down',down:'down',starting:'starting',draining:'owner','breaker open':'down'};
let pendingSeen='';
async function pending(){
  const k=keyBox.value.trim(), box=document.getElementById('pending');
  if(!k){box.innerHTML='';pendingSeen='';return;}
  const r=await fetch('/admin/pending',{headers:{Authorization:'Bearer '+k}});
  if(!r.ok){box.innerHTML='';pendingSeen='';return;}
  const list=await r.json(), sig=JSON.stringify(list.map(p=>p.id));
  if(sig===pendingSeen) return;              // unchanged: keep the admin's role choice
  pendingSeen=sig;
  box.innerHTML=list.map(p=>`<div class="join"><div class="who"><b>${esc(p.machine)}</b> wants to join the fleet<br>
    <span class="sub">${esc(p.os)} &middot; ${p.ram_total_gb??'?'} GB RAM &middot; ${esc(p.ip)}${p.llama_found?'':' &middot; <span class="warn">llama.cpp not installed</span>'}${p.replaces?' &middot; <span class="warn">replaces a machine with this name</span>':''}</span></div>
    <div><div class="sub" style="margin:0">Code on that machine</div><div class="code">${esc(p.code)}</div></div>
    <select id="role-${p.id}"><option value="bonus">bonus: only while its owner is away</option><option value="backbone">backbone: always available</option></select>
    <button class="ok" onclick="decide('${p.id}','approve')">Approve</button><button class="no" onclick="decide('${p.id}','reject')">Reject</button></div>`).join('');
}
async function decide(id,action){
  const role=(document.getElementById('role-'+id)||{}).value||'bonus';
  await fetch('/admin/pair/'+id+'/'+action,{method:'POST',headers:{Authorization:'Bearer '+keyBox.value.trim(),'Content-Type':'application/json'},body:JSON.stringify({role})});
  pendingSeen='';await pending();
}
const ROLES=[['user','user'],['viewer','viewer'],['operator','operator'],['admin','admin']];
function roleSel(id,cur,onch){return `<select id="${id}"${onch?` onchange="${onch}"`:''}>`+ROLES.map(([v,t])=>`<option value="${v}"${v===cur?' selected':''}>${t}</option>`).join('')+'</select>';}
function post(url,body){return fetch(url,{method:'POST',headers:{Authorization:'Bearer '+keyBox.value.trim(),'Content-Type':'application/json'},body:JSON.stringify(body||{})});}
let accSeen='';
async function accessReq(){
  const box=document.getElementById('access'), r=await fetch('/admin/access-requests',auth());
  if(!r.ok){box.innerHTML='';accSeen='';return;}
  const list=await r.json(), sig=JSON.stringify(list.map(a=>a.id));
  if(sig===accSeen) return; accSeen=sig;
  box.innerHTML=list.map(a=>`<div class="join"><div class="who"><b>${esc(a.person)}</b> asks for access<br>
    <span class="sub">${esc(a.device)} &middot; ${esc(a.ip)}</span></div>
    <div><div class="sub" style="margin:0">Code on their screen</div><div class="code">${esc(a.code)}</div></div>
    <select id="arole-${a.id}"><option value="user">user: chat and API</option><option value="viewer">viewer: also sees the dashboard</option>
      <option value="operator">operator: also drains machines</option><option value="admin">admin: everything</option></select>
    <input id="alimit-${a.id}" placeholder="daily token limit" style="width:130px;font:inherit;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:8px;padding:7px 10px">
    <button class="ok" onclick="accessDo('${a.id}','approve')">Give access</button><button class="no" onclick="accessDo('${a.id}','reject')">Reject</button></div>`).join('');
}
async function accessDo(id,action){
  await post('/admin/access/'+id+'/'+action,{role:(document.getElementById('arole-'+id)||{}).value,
    daily_limit:(document.getElementById('alimit-'+id)||{}).value});
  accSeen='';keysSeen='';await accessReq();await keys();
}
let keysSeen='';
async function keys(){
  const wrap=document.getElementById('keyswrap'), r=await fetch('/admin/keys',auth());
  if(!r.ok){wrap.style.display='none';keysSeen='';return;}
  wrap.style.display='block';
  document.getElementById('chaturl').textContent=location.protocol+'//'+(location.hostname==='localhost'||location.hostname==='127.0.0.1'?'THIS-MAC-IP':location.hostname)+':'+location.port+'/chat';
  const list=await r.json(), sig=JSON.stringify(list);
  const box=document.getElementById('keys');
  if(sig===keysSeen||box.contains(document.activeElement)) return; keysSeen=sig;
  box.innerHTML='<table><tr><th>Name</th><th>Role</th><th>Daily limit</th><th>Today</th><th>Key</th><th></th></tr>'+list.map((k,i)=>`<tr class="dev">
    <td><b>${esc(k.name)}</b><div class="sub" style="margin:0">${k.via?esc(k.via)+' &middot; ':''}created ${esc(k.created||'-')}${k.rotated?' &middot; rotated '+esc(k.rotated):''}</div></td>
    <td>${roleSel('krole-'+i,k.role,`keyDo(${i},'role')`)}</td>
    <td><input id="klimit-${i}" value="${k.daily_limit??''}" placeholder="none" onchange="keyDo(${i},'limit')" style="width:100px;font:inherit;font-size:12px;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:7px;padding:5px 9px"></td>
    <td>${k.tokens_today.toLocaleString()} tokens<div class="sub" style="margin:0">${k.requests_today} requests</div></td>
    <td><span class="sub">${esc(k.prefix||'')}</span></td>
    <td><button onclick="keyDo(${i},'rotate')">New secret</button> <button onclick="keyDo(${i},'revoke')">Revoke</button></td></tr>`).join('')+'</table>';
  box.dataset.names=JSON.stringify(list.map(k=>k.name));
}
function showKey(title,key,j){
  j=j||{};
  document.getElementById('newkey').innerHTML=`<div class="join" style="border-color:#5fd38d"><div class="who"><b>${esc(title)}</b><br>
   <span class="sub">Shown only once. On a phone: scan the code with the camera and the chat opens already signed in.</span>
   ${j.chat_url?`<div class="sub" style="margin-top:6px">Or open: <span style="user-select:all">${esc(j.chat_url)}</span></div>`:''}</div>
   ${j.qr_svg?`<div style="background:#fff;border-radius:8px;padding:4px;line-height:0">${j.qr_svg}</div>`:''}
   <code style="font-size:14px;user-select:all">${esc(key)}</code>
   <button onclick="navigator.clipboard&&navigator.clipboard.writeText('${esc(key)}');this.textContent='Copied'">Copy</button>
   <button class="no" onclick="document.getElementById('newkey').innerHTML=''">Done</button></div>`;
}
async function newKey(){
  const n=document.getElementById('nk-name'), r=await post('/admin/keys',{name:n.value,role:document.getElementById('nk-role').value,daily_limit:document.getElementById('nk-limit').value});
  const j=await r.json(); if(!r.ok){alertBox(j);return;}
  showKey('Key for '+j.name+' ('+j.role+')',j.key,j); n.value=''; keysSeen='';await keys();
}
function alertBox(j){document.getElementById('newkey').innerHTML=`<div class="sub warn">${esc((j.error||{}).message||'failed')}</div>`;}
async function keyDo(i,action){
  const name=JSON.parse(document.getElementById('keys').dataset.names)[i];
  if(action==='revoke'&&!confirm('Revoke the key "'+name+'"? Apps and devices using it stop working at once.')) return;
  const body=action==='role'?{role:document.getElementById('krole-'+i).value}:action==='limit'?{daily_limit:document.getElementById('klimit-'+i).value}:{};
  const r=await post('/admin/keys/'+encodeURIComponent(name)+'/'+action,body), j=await r.json();
  if(!r.ok) alertBox(j); else if(action==='rotate') showKey('New secret for '+name+' (the old one keeps working for '+j.grace_hours+' h)',j.key,j);
  document.activeElement&&document.activeElement.blur(); keysSeen='';await keys();
}
let devSeen='';
async function devices(){
  const r=await fetch('/admin/devices',auth()), wrap=document.getElementById('devwrap');
  if(!r.ok){wrap.style.display='none';devSeen='';return;}
  const j=await r.json();
  const sig=JSON.stringify([j.devices.map(d=>[d.id,d.state,d.online]),j.other_devices.length]);
  if(sig===devSeen) return;                    // unchanged: keep the admin's role choice
  devSeen=sig; wrap.style.display='block';
  const box=document.getElementById('devices');
  const pill={available:['ready','ready to invite'],sent:['starting','invited: waiting for the user'],
    accepted:['serving','joined'],joined:['serving','in the fleet'],declined:['owner','user said not now'],
    expired:['down','invitation expired'],cancelled:['down','invitation cancelled']};
  const hw=a=>a==='nvidia'?'NVIDIA GPU':a==='apple'?'Apple Silicon':'CPU';
  const rows=j.devices.map(d=>{
    const [c,t]=pill[d.state]||['down',d.state];
    const canInvite=['available','declined','expired','cancelled'].includes(d.state)&&d.online;
    const act=canInvite?`<select id="drole-${d.id}"><option value="bonus">bonus: only while the owner is away</option><option value="backbone">backbone: always available</option></select>
        <button class="ok" onclick="invite('${d.id}')">Invite</button>`
      :d.state==='sent'?`<button onclick="devact('${d.id}','cancel')">Cancel</button>`:'';
    return `<tr class="dev"><td><b>${esc(d.machine)}</b>${d.user?'<div class="sub" style="margin:0">user '+esc(d.user)+'</div>':''}</td>
      <td>${hw(d.accel)} &middot; ${d.ram_total_gb??'?'} GB<div class="sub" style="margin:0">${esc(d.os)} &middot; ${esc(d.ip)}${d.llama_found?'':' &middot; <span class="warn">llama.cpp missing</span>'}</div></td>
      <td><span class="pill ${d.online?c:'down'}">${d.online?t:'offline'}</span></td><td>${act}</td></tr>`;}).join('');
  const others=j.other_devices.length?`<div class="others">Other devices seen on the network, without Fleet Helper:
      ${j.other_devices.map(o=>'<span>'+esc(o.name||o.ip)+(o.name?' '+esc(o.ip):'')+'</span>').join('')}
      <br>To add a computer, install Fleet Helper on it once (Install Fleet Helper). It then appears above.</div>`:'';
  box.innerHTML=(j.devices.length?'<table><tr><th>Computer</th><th>Hardware</th><th>Status</th><th></th></tr>'+rows+'</table>'
    :'<div class="sub">No computer has Fleet Helper yet. Install it on a computer and it appears here.</div>')+others;
}
async function invite(id){
  const role=(document.getElementById('drole-'+id)||{}).value||'bonus';
  await fetch('/admin/devices/'+id+'/invite',{method:'POST',headers:{Authorization:'Bearer '+keyBox.value.trim(),'Content-Type':'application/json'},body:JSON.stringify({role})});
  devSeen='';await devices();
}
async function devact(id,a){
  await fetch('/admin/devices/'+id+'/'+a,{method:'POST',headers:{Authorization:'Bearer '+keyBox.value.trim()}});
  devSeen='';await devices();
}
let netSeen='', netAt=0;
async function netScan(force){
  if(!force&&Date.now()-netAt<5000) return; netAt=Date.now();
  const r=await fetch('/admin/network'+(force?'?refresh=1':''),auth()); if(!r.ok) return;
  const j=await r.json(), info=document.getElementById('netinfo'), box=document.getElementById('net');
  info.innerHTML=(j.scanning?'Scanning the network&hellip; ':'')+(j.scanned_s_ago!=null?`Network ${esc(j.subnet)} scanned ${j.scanned_s_ago} s ago (${j.took_s} s). `:
    'Not scanned yet. A scan checks a few ports on every address in this network, which some company networks treat as suspicious: it runs only when an admin clicks Scan again. ')+
    `Types are guesses from which services answer. Join page for any device: <b>${esc(j.join_url)}</b>`+
    ` &middot; Guest Wi-Fi networks often hide devices from each other.`;
  const sig=JSON.stringify(j.hosts); if(sig===netSeen) return; netSeen=sig;
  if(!j.hosts.length){box.innerHTML='<div class="sub">'+(j.scanning?'Looking&hellip;':'Nothing found yet.')+'</div>';return;}
  const pill={in:['serving','in the fleet'],invite:['ready','can be invited'],install:['starting','needs Fleet Helper'],
    chat:['serving','can use the AI'],no:['down','cannot join'],unknown:['owner','unknown']};
  box.innerHTML='<table><tr><th>Address</th><th>Looks like</th><th>Can it join?</th><th>Why</th><th></th></tr>'+j.hosts.map(h=>{
    const [c,t]=pill[h.can_join]||['down',h.can_join];
    const act=h.action==='chat'?`<button onclick="chatFor('${esc(h.name||h.kind)}')">Give chat access</button>`
      :h.action==='join'?`<button onclick="navigator.clipboard&&navigator.clipboard.writeText('${esc(j.join_url)}');this.textContent='Link copied'">Copy join link</button>`:'';
    return `<tr class="dev"><td>${esc(h.ip)}${h.name?'<div class="sub" style="margin:0">'+esc(h.name)+'</div>':''}</td><td>${esc(h.kind)}</td>
      <td><span class="pill ${c}">${t}</span></td><td class="sub" style="margin:0;font-size:12px">${esc(h.reason)}</td><td>${act}</td></tr>`;}).join('')+'</table>';
}
function chatFor(name){
  const n=document.getElementById('nk-name'); n.value=name.replace(/[^A-Za-z0-9 _-]/g,'').slice(0,30)||'phone';
  document.getElementById('nk-role').value='user'; n.scrollIntoView({behavior:'smooth',block:'center'}); n.focus();
}
async function machineDo(name,action){
  if(action==='remove'&&!confirm('Remove '+name+' from the fleet? Its models stop. It can be invited again later.')) return;
  const r=await fetch('/admin/machine/'+encodeURIComponent(name)+'/'+action,{method:'POST',headers:{Authorization:'Bearer '+keyBox.value.trim()}});
  if(!r.ok){const j=await r.json();alert((j.error||{}).message||'failed');}
  document.activeElement&&document.activeElement.blur(); await machines();
}
function auth(){return {headers:{Authorization:'Bearer '+keyBox.value.trim()}};}
async function slo(){
  const r=await fetch('/admin/slo',auth()); if(!r.ok) return;
  const s=await r.json(), f=v=>v==null?'-':v, pct=v=>v==null?'-':(100*v).toFixed(1)+'%';
  const burn=s.error_budget_burn_rate, warn=burn!=null&&burn>1;
  document.getElementById('slo').innerHTML=`<div class="grid" style="margin-bottom:6px">
   <div class="card"><div class="meta">Availability (last ${s.window_s/60} min, target ${pct(s.availability_target)})</div><div class="name" style="font-size:22px">${pct(s.availability)}</div><div class="meta ${warn?'warn':''}">error budget burn ${f(burn)}x &middot; ${s.requests} requests, ${s.errors} errors</div></div>
   <div class="card"><div class="meta">Time to first token (interactive)</div><div class="name" style="font-size:22px">p95 ${f(s.ttft_p95_s)} s</div><div class="meta">p50 ${f(s.ttft_p50_s)} s &middot; p99 ${f(s.ttft_p99_s)} s &middot; ${pct(s.ttft_within_target)} under ${s.ttft_target_s} s</div></div>
   <div class="card"><div class="meta">Request time</div><div class="name" style="font-size:22px">p95 ${f(s.latency_p95_s)} s</div><div class="meta">p50 ${f(s.latency_p50_s)} s &middot; p99 ${f(s.latency_p99_s)} s</div></div></div>`;
}
async function deps(){
  const r=await fetch('/admin/deployments',auth()); if(!r.ok) return;
  const d=await r.json(), box=document.getElementById('deps'); box.className='';
  box.innerHTML='<table><tr><th>Deployment</th><th>Copies running / wanted</th><th>Autoscale range</th><th>Memory per copy</th><th>Allowed roles</th><th>Priority</th></tr>'+
   d.map(x=>`<tr><td>${esc(x.name)}<div class="sub" style="margin:0">${esc(x.about)}</div></td><td>${x.running} / ${x.desired}</td><td>${x.min} to ${x.max}</td><td>${x.mem_gb} GB</td><td>${esc(x.roles.join(', '))}${x.labels.length?' &middot; labels '+esc(x.labels.join(',')):''}</td><td>${x.priority}</td></tr>`).join('')+'</table>';
}
async function machines(){
  const j=await (await fetch('/machines',auth())).json(), box=document.getElementById('machines');
  if(box.contains(document.activeElement)&&document.activeElement.tagName==='SELECT') return;
  if(!j.machines.length){box.className='sub';box.textContent='No agents connected yet. Start agent.py on each machine.';return;}
  box.className='';
  const rows=j.machines.map(m=>{
    const chips=m.planned.map(x=>`<span class="chip ${m.running.includes(x)?'run':'wait'}">${esc(x)}${m.running.includes(x)?'':' (starting)'}</span>`).join('')||'<span class="sub">nothing fits</span>';
    const st=!m.online?'<span class="pill down">offline</span>':!m.llama_found?'<span class="pill down">no llama-server</span>':`<span class="pill ${m.role==='backbone'?'ready':'owner'}">${esc(m.role)}</span>`;
    const a=m.accel||{}, hw=a.type==='nvidia'?`NVIDIA ${esc(a.name||'')} (${a.vram_total_gb??'?'} GB VRAM)`:a.type==='apple'?`Apple ${esc(a.name||'Silicon')} (unified)`:`CPU${a.igpu?' &middot; '+esc(a.igpu):''}`;
    const mp=m.mem_pressure==null?'':` &middot; memory ${(100*m.mem_pressure).toFixed(0)}% used`;
    const risk=m.owner_return_10min==null?'':` &middot; owner back within 10 min: ${(100*m.owner_return_10min).toFixed(0)}%`;
    return `<tr><td>${esc(m.name)}${m.drained?' <span class="pill owner">draining</span>':''}<div class="sub" style="margin:0">${hw}${m.labels.length?' &middot; '+esc(m.labels.join(',')):''}</div></td><td>${st}</td><td>${m.ram_total_gb??'-'} GB<div class="sub" style="margin:0">${mp}</div></td><td>${m.planned_gb} / ${m.budget_gb} GB</td><td>${chips}</td><td>${esc(m.owner||'')}<div class="sub" style="margin:0">${risk}</div></td>
    <td class="dev" style="white-space:nowrap"><select onchange="machineDo('${esc(m.name)}',this.value)"><option value="bonus"${m.role==='bonus'?' selected':''}>bonus</option><option value="backbone"${m.role==='backbone'?' selected':''}>backbone</option></select>
      <button onclick="machineDo('${esc(m.name)}','${m.drained?'undrain':'drain'}')">${m.drained?'Undrain':'Drain'}</button>
      <button onclick="machineDo('${esc(m.name)}','remove')">Remove</button></td></tr>`;}).join('');
  const miss=j.unplaced.length?`<div class="sub warn" style="margin-top:8px">Missing copies: ${j.unplaced.map(u=>esc(u.model)+' ('+u.copies_missing+' cop'+(u.copies_missing>1?'ies':'y')+', '+esc(u.reason)+')').join(', ')}</div>`:'';
  box.innerHTML='<table><tr><th>Machine</th><th>Role</th><th>RAM</th><th>Models / budget</th><th>Assigned models</th><th>Owner</th><th></th></tr>'+rows+'</table>'+miss;
}
function card(n){
  const slots=[...Array(n.slots)].map((_,i)=>`<div class="slot ${i<n.inflight?'on':''}"></div>`).join('');
  const lv=Object.keys(n.speed_curve), mx=Math.max(1,...Object.values(n.speed_curve));
  const bars=lv.length?lv.map(k=>`<div class="bar" style="height:${100*n.speed_curve[k]/mx}%"><b>${n.speed_curve[k]}</b><i>${k}x</i></div>`).join(''):'<span class="meta">not measured yet</span>';
  const h=n.health==null?'-':Math.round(n.health*100)+'%';
  return `<div class="card"><div class="top"><span class="name">${n.name}</span>
   <span class="pill ${cls[n.status]}">${n.status}</span></div>
   <div class="meta">${esc(n.machine)} &middot; model ${esc(n.model)}</div>
   <div class="slots">${slots}</div>
   <div class="row"><span>Running now</span><span>${n.inflight} / ${n.slots}</span></div>
   <div class="row"><span>Health vs its best</span><span class="${n.throttled?'warn':''}">${h}${n.throttled?' throttled':''}</span></div>
   <div class="row"><span>100-token answer, predicted</span><span>${n.est_100_tokens_s}s (p90 ${n.est_100_tokens_p90_s}s)</span></div>
   <div class="row"><span>Prefill speed</span><span>${n.prefill_tps} tok/s${n.prefill_measured?'':' (estimate)'}</span></div>
   <div class="row"><span>KV cache hits</span><span>${Math.round(100*n.cache_hit)}%</span></div>
   <div class="row"><span>Hardware / breaker</span><span>${esc(n.accel)} &middot; <span class="${n.breaker==='open'?'warn':''}">${n.breaker}</span></span></div>
   <div class="row"><span>Served / failures</span><span>${n.served} / ${n.failures}</span></div>
   ${n.agent?`<div class="row"><span>Owner</span><span>${n.agent}</span></div>`:''}
   ${n.thermal?`<div class="row"><span>Thermal</span><span>${n.thermal}</span></div>`:''}
   <div class="meta" style="margin-top:10px">Decode tokens/s per request by machine load</div>
   <div class="bars" style="margin-bottom:18px">${bars}</div></div>`;
}
async function tick(){
  try{
    const fr=await fetch('/fleet',auth());
    document.getElementById('gate').style.display=fr.ok?'none':'block';
    if(!fr.ok){document.getElementById('grid').innerHTML='';return;}
    const f=await fr.json(); document.getElementById('grid').innerHTML=f.map(card).join('');
    const e=await (await fetch('/events',auth())).json(); document.getElementById('log').innerHTML=e.map(x=>`<div>${esc(x)}</div>`).join('');
    await slo(); await deps();
    await pending();
    await accessReq();
    await devices();
    await netScan(false);
    await keys();
    await machines();
    await usage();
  }catch(err){}
}
tick(); setInterval(tick,1000);
</script></body></html>"""

CHAT_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fleet chat</title>
<style>
 *{box-sizing:border-box} body{margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#0f1115;color:#e6e6e6;display:flex;flex-direction:column;height:100vh}
 header{display:flex;gap:10px;align-items:center;padding:12px 16px;border-bottom:1px solid #262b35}
 header{flex-wrap:wrap} header b{font-size:16px;flex:1 0 auto} header a{color:#6cb6ff;font-size:13px;text-decoration:none}
 #key{width:180px} @media (max-width:600px){#key{order:9;width:100%}}
 select,button,textarea{font:inherit;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:8px}
 select{padding:6px 8px} #log{flex:1;overflow:auto;padding:16px;display:flex;flex-direction:column;gap:12px}
 .msg{max-width:780px;width:fit-content;padding:10px 14px;border-radius:12px;white-space:pre-wrap;line-height:1.45}
 .user{align-self:flex-end;background:#1d3b5c} .assistant{background:#181b22;border:1px solid #262b35}
 .meta{font-size:11px;color:#8b93a1;margin-top:6px} .switch{color:#f0b65a}
 form{display:flex;gap:8px;padding:12px 16px;border-top:1px solid #262b35}
 textarea{flex:1;resize:none;height:48px;padding:10px} button{padding:0 18px;background:#2f6db5;border:none;font-weight:600}
 button:disabled{opacity:.5}
</style></head><body>
<header><b>Fleet chat</b><input id="key" type="password" placeholder="API key sk-fleet-..." style="font:inherit;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:8px;padding:6px 8px">
<select id="model"></select><a href="/" target="_blank">dashboard</a>
<a href="#" id="clear">new chat</a></header>
<div id="ask" style="display:none;padding:28px 16px;max-width:520px">
 <h2 style="font-size:18px;margin:0 0 6px">Ask for access</h2>
 <div class="meta" style="font-size:13px;margin-bottom:14px">Type your name. The fleet admin sees your request and gives this device access. No key to copy.</div>
 <div style="display:flex;gap:8px"><input id="who" placeholder="Your name" style="flex:1;font:inherit;color:#e6e6e6;background:#181b22;border:1px solid #2c3240;border-radius:8px;padding:10px">
 <button id="askgo" style="padding:0 18px">Request access</button></div>
 <div id="askst" style="margin-top:16px"></div>
 <div class="meta" style="margin-top:18px">Have a key already? Paste it in the box at the top.</div></div>
<div id="log"></div>
<form id="f"><textarea id="in" placeholder="Ask anything - Enter to send, Shift+Enter for a new line"></textarea>
<button id="go">Send</button></form>
<script>
const log=document.getElementById('log'), input=document.getElementById('in'), go=document.getElementById('go'), model=document.getElementById('model');
let msgs=[], busy=false;
const keyBox=document.getElementById('key');
try{keyBox.value=localStorage.getItem('fleetKey')||'';}catch(e){}
if(location.hash.startsWith('#k=')){                 // opened from a QR code or the join page
  keyBox.value=decodeURIComponent(location.hash.slice(3));
  try{localStorage.setItem('fleetKey',keyBox.value);}catch(e){}
  history.replaceState(null,'','/chat');
}
function auth(){return {Authorization:'Bearer '+keyBox.value.trim()};}
const ask=document.getElementById('ask'), askst=document.getElementById('askst');
document.getElementById('askgo').onclick=async()=>{
  const who=document.getElementById('who').value.trim(); if(!who){askst.textContent='Please type your name.';return;}
  const r=await fetch('/access/request',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:who})});
  const j=await r.json(); if(!r.ok){askst.textContent=(j.error||{}).message||'Could not send the request.';return;}
  askst.innerHTML=`<div class="meta" style="font-size:13px">Your code (the admin sees the same code):</div>
    <div style="font:600 34px ui-monospace,Menlo,monospace;letter-spacing:6px;color:#6cb6ff;margin:4px 0">${j.code}</div>
    <div class="meta" style="font-size:13px">Waiting for the admin to approve&hellip;</div>`;
  const poll=setInterval(async()=>{
    const s=await fetch('/access/status/'+j.request_id); if(s.status===404){clearInterval(poll);askst.textContent='The request expired. Please ask again.';return;}
    const st=await s.json();
    if(st.status==='approved'){clearInterval(poll);keyBox.value=st.key;try{localStorage.setItem('fleetKey',st.key);}catch(e){}
      ask.style.display='none';log.innerHTML='';loadModels();bubble('assistant','Access granted ('+st.role+'). This device is set up: ask anything.');}
    else if(st.status==='rejected'){clearInterval(poll);askst.textContent='The admin did not approve this request.';}
  },2000);
};
function loadModels(){
  fetch('/v1/models',{headers:auth()}).then(r=>{ask.style.display=r.ok?'none':'block';return r.ok?r.json():{data:[]};}).then(j=>{
    model.innerHTML='';
    for(const m of j.data){const o=document.createElement('option');o.textContent=m.id;model.appendChild(o);}
    if(j.data.some(m=>m.id==='__DEFAULT__')) model.value='__DEFAULT__';

  });
}
keyBox.onchange=()=>{try{localStorage.setItem('fleetKey',keyBox.value.trim());}catch(e){} log.innerHTML='';loadModels();};
loadModels();
function bubble(role,text){const d=document.createElement('div');d.className='msg '+role;const t=document.createElement('div');t.textContent=text;d.appendChild(t);log.appendChild(d);log.scrollTop=log.scrollHeight;return d;}
document.getElementById('clear').onclick=e=>{e.preventDefault();if(!busy){msgs=[];log.innerHTML='';}};
input.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send();}});
document.getElementById('f').onsubmit=e=>{e.preventDefault();send();};
async function send(){
  const text=input.value.trim(); if(!text||busy) return;
  busy=true; go.disabled=true; input.value='';
  msgs.push({role:'user',content:text}); bubble('user',text);
  const box=bubble('assistant',''), body=box.firstChild, meta=document.createElement('div'); meta.className='meta'; box.appendChild(meta);
  let out='', n=0, notes=[]; const t0=performance.now();
  try{
    const res=await fetch('/v1/chat/completions',{method:'POST',headers:Object.assign({'Content-Type':'application/json'},auth()),
      body:JSON.stringify({model:model.value,stream:true,messages:msgs})});
    if(!res.ok){let m=await res.text();try{m=JSON.parse(m).error.message;}catch(e){} throw new Error(m);}
    const reader=res.body.getReader(), dec=new TextDecoder(); let buf='';
    while(true){
      const {done,value}=await reader.read(); if(done) break;
      buf+=dec.decode(value,{stream:true}); let i;
      while((i=buf.indexOf('\\n'))>=0){
        const line=buf.slice(0,i).trim(); buf=buf.slice(i+1);
        if(line.startsWith(':')){notes.push(line.slice(1).trim());
          meta.innerHTML=notes.map(x=>x.startsWith('switched')?'<span class="switch">'+x+'</span>':x).join(' &rarr; ');continue;}
        if(!line.startsWith('data:')) continue;
        const d=line.slice(5).trim(); if(d==='[DONE]') continue;
        let o; try{o=JSON.parse(d);}catch(err){continue;}
        if(o.error){out+='\\n[error: '+o.error.message+']';body.textContent=out;continue;}
        const p=o.choices&&o.choices[0]&&o.choices[0].delta&&o.choices[0].delta.content;
        if(p){out+=p;n++;body.textContent=out;log.scrollTop=log.scrollHeight;}
      }
    }
    msgs.push({role:'assistant',content:out});
    const s=(performance.now()-t0)/1000;
    meta.innerHTML+=' &middot; '+n+' tokens in '+s.toFixed(1)+'s ('+Math.round(n/s)+' tokens/s)';
  }catch(err){
    msgs.pop(); body.textContent='Error: '+err.message;
  }
  busy=false; go.disabled=false; input.focus();
}
</script></body></html>"""

_STYLE = """<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
 *{box-sizing:border-box} body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#0f1115;color:#e6e6e6;margin:0;padding:24px 18px}
 main{max-width:620px;margin:0 auto} h1{font-size:22px;margin:0 0 6px} h2{font-size:16px;margin:0 0 6px}
 .sub{color:#8b93a1;font-size:14px;line-height:1.5} .card{background:#181b22;border:1px solid #262b35;border-radius:12px;padding:18px;margin:16px 0}
 .btn{display:inline-block;font:inherit;font-weight:600;color:#fff;background:#2f6db5;border:none;border-radius:9px;padding:11px 18px;text-decoration:none;cursor:pointer}
 .btn.alt{background:#262b35} input{font:inherit;color:#e6e6e6;background:#0f1115;border:1px solid #2c3240;border-radius:9px;padding:11px;width:100%}
 ol{padding-left:20px;line-height:1.6;font-size:14px;color:#c9ced8} code{background:#262b35;border-radius:5px;padding:2px 6px;font-size:13px}
 .code{font:600 34px ui-monospace,Menlo,monospace;letter-spacing:6px;color:#6cb6ff;margin:6px 0}
</style>"""

JOIN_PAGE = """<!doctype html><html><head><title>Join the AI fleet</title>""" + _STYLE + """</head><body><main>
<h1>Company AI</h1><div class="sub">Private AI that runs on the office's own computers. Nothing leaves the network.</div>

<div class="card" id="use"><h2>Use the AI on this device</h2>
<div class="sub">Type your name and tap Request access. The admin approves it on their screen, and this device is set up by itself: no key to copy.</div>
<div style="display:flex;gap:8px;margin-top:12px"><input id="who" placeholder="Your name"><button class="btn" id="go">Request access</button></div>
<div id="st" style="margin-top:14px"></div></div>

<div class="card" id="give" style="display:none"><h2>Share this computer's power (optional)</h2>
<div class="sub" id="givewhy">Install Fleet Helper once. It does nothing until the admin invites this computer and you click
<b>Allow</b>, and as a "bonus" computer it only works while you are away and stops the moment you return.</div>
<div id="dl" style="margin-top:12px"></div></div>

<div class="card" id="phone" style="display:none"><h2>Why this phone cannot share its power</h2>
<div class="sub">Phones and tablets cannot run the AI models: they have too little memory, and iOS and Android do not
let apps run a server in the background. A phone can still use the AI with the button above.</div></div>
<script>
const ua=navigator.userAgent, isPhone=/iPhone|iPad|Android|Mobile/.test(ua)||(navigator.maxTouchPoints>1&&/Macintosh/.test(ua));
const isMac=!isPhone&&/Macintosh/.test(ua), isWin=/Windows/.test(ua);
if(isPhone) document.getElementById('phone').style.display='block';
if(isMac||isWin){
  const g=document.getElementById('give'); g.style.display='block';
  document.getElementById('dl').innerHTML=isMac?`<a class="btn" href="/join/helper-mac.zip">Download Fleet Helper for Mac</a>
   <ol><li>Open <b>Downloads</b> and double-click <b>Fleet-Helper-mac.zip</b>.</li>
   <li>In the <b>Fleet Helper</b> folder, double-click <b>Install Fleet Helper</b>.</li>
   <li>If macOS says it cannot verify the file: click <b>Done</b>, open <b>System Settings &rarr; Privacy &amp; Security</b>,
       scroll down, click <b>Open Anyway</b> next to "Install Fleet Helper", then <b>Open</b>. (Needed once: the file is not signed by Apple.)</li>
   <li>The window closes by itself. That's all: the admin can now invite this Mac.</li></ol>
   <div class="sub">Needs Python 3 (most Macs ask to install it the first time; click Install).</div>`
  :`<a class="btn" href="/join/helper-windows.zip">Download Fleet Helper for Windows</a>
   <ol><li>Open <b>Downloads</b>, right-click <b>Fleet-Helper-windows.zip</b> &rarr; <b>Extract All</b> &rarr; <b>Extract</b>.</li>
   <li>In the <b>Fleet Helper</b> folder, double-click <b>Install Fleet Helper</b>.</li>
   <li>If Windows says "Windows protected your PC": click <b>More info</b> &rarr; <b>Run anyway</b>. (Needed once: the file is not signed.)</li>
   <li>The window closes by itself. That's all: the admin can now invite this PC.</li></ol>
   <div class="sub">Needs Python 3 from <a style="color:#6cb6ff" href="https://www.python.org/downloads/">python.org</a> (tick "Add python.exe to PATH").</div>`;
}
let saved=''; try{saved=localStorage.getItem('fleetKey')||'';}catch(e){}
if(saved){document.getElementById('use').innerHTML='<h2>This device already has access</h2><a class="btn" href="/chat">Open the chat</a>';}
const st=document.getElementById('st');
document.getElementById('go')&&(document.getElementById('go').onclick=async()=>{
  const who=document.getElementById('who').value.trim(); if(!who){st.textContent='Please type your name.';return;}
  const r=await fetch('/access/request',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:who})});
  const j=await r.json(); if(!r.ok){st.textContent=(j.error||{}).message||'Could not send the request.';return;}
  st.innerHTML=`<div class="sub">Your code (the admin sees the same code):</div><div class="code">${j.code}</div><div class="sub">Waiting for the admin&hellip;</div>`;
  const poll=setInterval(async()=>{
    const s=await fetch('/access/status/'+j.request_id);
    if(s.status===404){clearInterval(poll);st.textContent='The request expired. Please ask again.';return;}
    const x=await s.json();
    if(x.status==='approved'){clearInterval(poll);try{localStorage.setItem('fleetKey',x.key);}catch(e){}
      st.innerHTML='<div class="sub">Approved. Opening the chat&hellip;</div>';setTimeout(()=>location.href='/chat#k='+encodeURIComponent(x.key),600);}
    else if(x.status==='rejected'){clearInterval(poll);st.textContent='The admin did not approve this request.';}
  },2000);
});
</script></main></body></html>"""

SETUP_PAGE = """<!doctype html><html><head><title>Fleet setup</title>""" + _STYLE + """</head><body><main>
<h1>Your fleet is running</h1>
<div class="card" id="box"><div class="sub">Loading&hellip;</div></div>
<script>
const box=document.getElementById('box'), token=location.hash.slice(1);
(async()=>{
  const r=await fetch('/setup/claim',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token})});
  const j=await r.json();
  if(!r.ok){box.innerHTML='<h2>Setup already done</h2><div class="sub">'+((j.error||{}).message||'')+
    '</div><p><a class="btn" href="/">Open the dashboard</a></p>';return;}
  try{localStorage.setItem('fleetKey',j.key);}catch(e){}
  box.innerHTML=`<h2>Your admin key</h2>
   <div class="sub">This browser is already signed in with it. Save a copy in your password manager:
   it is shown only this once (only a fingerprint of it is stored).</div>
   <p><code style="font-size:15px;user-select:all">${j.key}</code></p>
   <p><a class="btn" href="/">Open the dashboard</a></p>
   <div class="sub">Other devices on the Wi-Fi join at <b>${j.public_url}/join</b></div>`;
  history.replaceState(null,'','/setup');
})();
</script></main></body></html>"""
