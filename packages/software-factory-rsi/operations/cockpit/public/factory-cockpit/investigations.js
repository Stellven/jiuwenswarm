'use strict';
const byId=id=>document.getElementById(id);
const node=(tag,body)=>{const e=document.createElement(tag);e.textContent=body??'';return e;};
let listVersion, renderedId, running=false, again=false;
const operatorLink=/^#operator=([a-f0-9]{64})(?:&case=([a-f0-9]{64}))?$/.exec(location.hash);
if (operatorLink) {
  sessionStorage.setItem('rsiOperator',operatorLink[1]);
  history.replaceState(null,'',location.pathname+(operatorLink[2]?'#'+operatorLink[2]:''));
}
async function read(url) {
  const response=await fetch(url,{headers:{'X-RSI-Operator':sessionStorage.getItem('rsiOperator')??''},cache:'no-store'});
  if (response.status===403) throw Error('Open the cockpit using your operator link.');
  if (!response.ok) throw Error('Journal unavailable · reconnecting');
  return response.json();
}
function showList(list,selected) {
  const version=JSON.stringify([list,selected]);
  if (version===listVersion) return;
  const entries=list.map(t=>{
    const a=node('a',t.title);
    a.href='#'+t.id;
    a.dataset.testid='investigation-select';
    if (t.id===selected) a.setAttribute('aria-current','true');
    a.append(node('small',[t.run,t.status].filter(Boolean).join(' · ')));
    return a;
  });
  byId('threads').replaceChildren(...entries);
  listVersion=version;
}
function entry(row) {
  const li=node('li');
  const meta=node('div',row.role+(row.at?' · '+row.at.replace('T',' ').replace(/\.\d+Z$/,' UTC'):''));
  meta.className='entry-meta';
  li.append(meta,node('p',row.body));
  if (row.details.length || row.ref) {
    const details=node('details'),list=node('dl');
    details.append(node('summary',row.role==='Orchestrator'&&row.details.some(d=>d.label.startsWith('Corpus'))?'Diagnosis input and evidence':'Evidence'));
    for (const d of row.details) {
      const dd=node('dd',d.body);
      if (d.url && d.url.startsWith('https://')) {
        const a=node('a',d.locator||'Source');a.href=d.url;a.target='_blank';a.rel='noreferrer';
        dd.append(document.createElement('br'),a);
      }
      if (d.ref) dd.append(node('code',d.ref));
      if (/^[a-f0-9]{64}$/.test(d.case_id)) {
        const a=node('a','Open prior investigation');a.href='#'+d.case_id;dd.append(a);
      }
      list.append(node('dt',d.label),dd);
    }
    details.append(list);
    if (row.ref) details.append(node('code',row.ref));
    li.append(details);
  }
  return li;
}
function showThread(t) {
  const transcript=byId('transcript');
  if (renderedId!==t?.id) {
    transcript.replaceChildren();
    renderedId=t?.id;
  }
  byId('subject').textContent=t?.title??'No investigations yet';
  byId('run').textContent=t?[t.run,t.id.slice(0,12)].filter(Boolean).join(' / '):'';
  byId('state').textContent=t?.status??'Waiting for an observer or Lab request.';
  if (!t) return;
  // Preserve expanded evidence during polling and insert linked reports in journal order.
  const existing=new Map([...transcript.children].map(li=>[Number(li.dataset.seq),li]));
  for (const [i,row] of t.messages.entries()) {
    let li=existing.get(row.seq);
    existing.delete(row.seq);
    if (!li) {li=entry(row);li.dataset.seq=row.seq;}
    if (li!==transcript.children[i]) transcript.insertBefore(li,transcript.children[i]??null);
  }
  for (const stale of existing.values()) stale.remove();
}
async function poll() {
  if (running) {again=true;return;}
  running=true;
  const hash=location.hash.slice(1);
  try {
    const list=await read('/operator/investigations');
    const id=hash?list.find(t=>t.id===hash)?.id:list[0]?.id;
    const thread=id?await read('/operator/investigations/'+id):null;
    if (location.hash.slice(1)!==hash) return;
    if (id && id!==hash) history.replaceState(null,'','#'+id);
    showList(list,id);showThread(thread);
    if (hash && !id) {byId('subject').textContent='Investigation not found';byId('state').textContent='';}
    byId('connection').textContent='Live · updates every 3s';
  } catch(error) {byId('connection').textContent=error.message;}
  finally {running=false;if (again) {again=false;void poll();}}
}
addEventListener('hashchange',poll);
void poll();
setInterval(poll,3000);
