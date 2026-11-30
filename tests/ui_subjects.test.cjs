const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const app = fs.readFileSync('arxiv_downloader/static/app.js', 'utf8');
const html = fs.readFileSync('arxiv_downloader/templates/index.html', 'utf8');
const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
const oldCriteria = {keywords:['older words'],fields:['title','abstract'],match:'any',date_from:'2023-01-01',date_to:'2023-12-31',date_type:'submitted',max_results:null,categories:[]};
const paper = {arxiv_id:'1234.56789',version:'v2',title:'Study',authors:['Author'],summary:'Abstract',published:'2024-01-05T12:00:00Z',updated:'2024-01-06T12:00:00Z',abs_url:'https://arxiv.org/abs/1234.56789'};
const resultFor = (id,criteria) => ({search_id:id,total:1,truncated:false,warning:null,papers:[paper],criteria});
function deferred(){ let resolve; const promise = new Promise(r=>{resolve=r;}); return {promise,resolve}; }
const response = (data) => ({ok:true,status:200,json:async()=>data});
class Element {
  constructor(tag='div'){this.tagName=tag.toUpperCase();this.children=[];this.events={};this.dataset={};this.value='';this.hidden=false;this.disabled=false;this.textContent='';this.attrs={};this.classList={toggle(){},remove(){},add(){}};}
  addEventListener(type,fn){(this.events[type] ||= []).push(fn);}
  async fire(type,event={}){const e={target:this,preventDefault(){},...event}; await this.propagate(type,e);}
  async propagate(type,event){for(const fn of this.events[type]||[]) await fn(event);if(this.parentNode) await this.parentNode.propagate(type,event);}
  append(...items){for(const item of items){if(item && item.tagName==='#FRAGMENT') this.append(...item.children);else {this.children.push(item);if(item && typeof item==='object')item.parentNode=this;}}}
  replaceChildren(...items){this.children=[];this.append(...items);}
  removeAttribute(name){delete this.attrs[name];}
  setAttribute(name,value){this.attrs[name]=String(value);}
  focus(){this.focused=true;}
  querySelectorAll(query){const found=[];const walk=(el)=>{for(const child of el.children||[]){if(query==='button'&&child.tagName==='BUTTON')found.push(child);if(query==='input[data-subject-code]'&&child.tagName==='INPUT'&&child.dataset.subjectCode)found.push(child);walk(child);}};walk(this);return found;}
}
function boot(initialStorage,fetchStub){
  const values = new Map(Object.entries(initialStorage));
  const storage={getItem:key=>values.has(key)?values.get(key):null,setItem:(key,value)=>values.set(key,String(value)),removeItem:key=>values.delete(key)};
  const map=Object.fromEntries(ids.map(id=>[id,new Element()]));
  for(const id of ['subjects-filter','subjects-list','subjects-reset','keywords','fields','date-from','date-to','date-type','max-results'])map[id].parentNode=map['criteria-fields'];
  const any=new Element('input');any.value='any';const all=new Element('input');all.value='all';
  map.fields.value='title,abstract';map.fields.options=['title,abstract','title','abstract','all'].map(value=>({value}));map['date-type'].value='submitted';
  map['search-form'].querySelector=selector=>selector.includes(':checked')?(all.checked?all:any):selector.includes('value="all"')?all:any;
  const document={getElementById:id=>map[id],createElement:tag=>new Element(tag),createDocumentFragment:()=>new Element('#fragment'),createTextNode:text=>({textContent:text})};
  const window={localStorage:storage,setTimeout:cb=>setImmediate(cb)};
  vm.runInNewContext(app,{document,window,fetch:fetchStub,URL,Intl,Number,JSON,String,Array,Set,Map,Promise,Error,console});
  return {ui:map,values};
}
const groups={groups:[{name:'Computer Science',subjects:[{code:'cs.AI',name:'Artificial Intelligence'}]}]};
const wait=()=>new Promise(resolve=>setTimeout(resolve,20));
function job(id,criteria=oldCriteria){return {id,kind:'search',status:'completed',message:'Готово',result:resultFor(id,criteria)};}
(async()=>{
  // Existing saved job, no cached criteria: changing keywords and dates must survive a slow response.
  const pending=deferred();
  const first=boot({'arxiv.lastSearchJob':'old'},async path=>{
    if(path==='/api/subjects')return response(groups);
    if(path==='/api/jobs/old')return pending.promise;
    if(path==='/api/jobs')return response({jobs:[]});
    throw Error(path);
  });
  first.ui.keywords.value='new user words';await first.ui.keywords.fire('input');
  first.ui['date-from'].value='2025-02-01';await first.ui['date-from'].fire('change');
  first.ui['date-to'].value='2025-02-15';await first.ui['date-to'].fire('input');
  pending.resolve(response(job('old')));await wait();
  assert.equal(first.ui.keywords.value,'new user words');
  assert.equal(first.ui['date-from'].value,'2025-02-01');
  assert.equal(first.ui['date-to'].value,'2025-02-15');
  assert.equal(first.ui['stale-warning'].hidden,false);
  assert.equal(first.ui['download-button'].disabled,true);
  // Filtering the catalogue is not a criterion; it must not prevent restoration or disable downloading.
  const pendingFilter=deferred();
  const second=boot({'arxiv.lastSearchJob':'old'},async path=>{
    if(path==='/api/subjects')return response(groups);
    if(path==='/api/jobs/old')return pendingFilter.promise;
    if(path==='/api/jobs')return response({jobs:[]});
    throw Error(path);
  });
  second.ui['subjects-filter'].value='cs.AI';await second.ui['subjects-filter'].fire('input');
  pendingFilter.resolve(response(job('old')));await wait();
  assert.equal(second.ui.keywords.value,'older words');
  assert.equal(second.ui['date-from'].value,'2023-01-01');
  assert.equal(second.ui['download-button'].disabled,false);
  // Selecting an old history item must also preserve edits made while its request is in flight.
  const pendingHistory=deferred();
  const third=boot({},async path=>{
    if(path==='/api/subjects')return response(groups);
    if(path==='/api/jobs')return response({jobs:[{id:'old',kind:'search',status:'completed'}]});
    if(path==='/api/jobs/old')return pendingHistory.promise;
    throw Error(path);
  });
  await wait();
  const openHistory=third.ui['history-list'].children[0].children[1].fire('click');
  third.ui.keywords.value='typed while history loads';await third.ui.keywords.fire('input');
  pendingHistory.resolve(response(job('old')));await openHistory;
  assert.equal(third.ui.keywords.value,'typed while history loads');
  assert.equal(third.ui['download-button'].disabled,true);
  assert.equal(third.ui['stale-warning'].hidden,false);
  // If a new search finishes while startup restoration is pending, the old result cannot replace it.
  const pendingOld=deferred();let newCriteria;
  const fourth=boot({'arxiv.lastSearchJob':'old'},async (path,options={})=>{
    if(path==='/api/subjects')return response(groups);
    if(path==='/api/jobs/old')return pendingOld.promise;
    if(path==='/api/jobs')return response({jobs:[]});
    if(path==='/api/search'){newCriteria=JSON.parse(options.body);return response({job_id:'new'});}
    if(path==='/api/jobs/new')return response(job('new',newCriteria));
    throw Error(path);
  });
  fourth.ui.keywords.value='new search';await fourth.ui.keywords.fire('input');
  fourth.ui['date-from'].value='2024-01-01';await fourth.ui['date-from'].fire('input');
  fourth.ui['date-to'].value='2024-12-31';await fourth.ui['date-to'].fire('input');
  await fourth.ui['search-form'].fire('submit');
  pendingOld.resolve(response(job('old')));await wait();
  assert.equal(fourth.ui.keywords.value,'new search');
  assert.equal(fourth.values.get('arxiv.lastSearchJob'),'new');
  assert.equal(fourth.ui['download-button'].disabled,false);
  // An old job paired with another job's locally cached parameters must not enable download.
  const differentCriteria = {...oldCriteria, keywords:['different cached words'], date_from:'2022-01-01', date_to:'2022-12-31'};
  const fifth = boot({'arxiv.lastSearchJob':'old', 'arxiv.lastSearchCriteria': JSON.stringify(differentCriteria)}, async path => {
    if (path === '/api/subjects') return response(groups);
    if (path === '/api/jobs/old') return response(job('old'));
    if (path === '/api/jobs') return response({jobs:[]});
    throw Error(path);
  });
  await wait();
  assert.equal(fifth.ui.keywords.value, 'different cached words');
  assert.equal(fifth.ui['date-from'].value, '2022-01-01');
  assert.equal(fifth.ui['download-button'].disabled, true, 'mismatching cached parameters must make result stale');
  assert.equal(fifth.ui['stale-warning'].hidden, false);
  // Every other displayed criterion must also participate in the comparison.
  for (const [field, value] of [
    ['fields', ['title']], ['match', 'all'], ['date_type', 'updated'],
    ['max_results', 7], ['categories', ['cs.AI']]
  ]) {
    const cached = {...oldCriteria, [field]: value};
    const view = boot({'arxiv.lastSearchJob':'old', 'arxiv.lastSearchCriteria':JSON.stringify(cached)}, async path => {
      if (path === '/api/subjects') return response(groups);
      if (path === '/api/jobs/old') return response(job('old'));
      if (path === '/api/jobs') return response({jobs:[]});
      throw Error(path);
    });
    await wait();
    assert.equal(view.ui['download-button'].disabled, true, `${field} mismatch must make result stale`);
  }
  console.log('OK: slow restore preserves all edited criteria; catalogue filter remains independent; history race and newer-search race handled');
})().catch(error=>{console.error(error);process.exitCode=1;});
