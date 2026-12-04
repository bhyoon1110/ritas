const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {JSDOM}=require('jsdom'),acorn=require('acorn');
const source=fs.readFileSync(path.join(__dirname,'../app/help_chat.js'),'utf8');
function setup(t,kind='ftir'){
 const dom=new JSDOM('<!doctype html><html><head></head><body><input id="secret" value="DO-NOT-SEND"></body></html>',{url:'http://localhost/'+kind,runScripts:'outside-only'});t.after(()=>dom.window.close());const w=dom.window,requests=[];
 w.XMLHttpRequest=class{open(method,url){this.method=method;this.url=url;}setRequestHeader(){}send(body){this.payload=JSON.parse(body);requests.push(this);}abort(){this.aborted=true;}respond(v,status=200){this.status=status;this.responseText=JSON.stringify(v);if(this.onload)this.onload();}};
 w.eval(source);const d=w.document,q=s=>d.querySelector(s);q('#rist-help-launcher').click();
 const answer={answer:'피크 삭제 후 Esc',mode:'llm',sources:[{id:'peak-delete',title:'피크 삭제',text:'클릭 후 Esc'}]};
 return {w,d,q,requests,answer,ask(text){q('textarea').value=text;q('.rh-compose button').click();}};
}
test('ES5, one helper, explicit question only, citations are escaped',t=>{
 acorn.parse(source,{ecmaVersion:5});const h=setup(t);h.w.eval(source);assert.equal(h.d.querySelectorAll('#rist-help-launcher').length,1);
 h.ask('피크 삭제');assert.equal(h.requests.length,1);assert.deepEqual(h.requests[0].payload,{question:'피크 삭제',context:'FTIR',history:[]});
 assert.equal(h.requests[0].url,'/api/v1/help/chat');h.requests[0].respond({...h.answer,answer:'<img src=x onerror=alert(1)>',sources:[{title:'<b>자료</b>',text:'<script>bad()</script>'}]});
 assert.equal(h.d.querySelectorAll('img,script').length,0);assert.match(h.q('.rh-log').textContent,/<img/);assert.match(h.q('summary').textContent,/<b>/);
 assert.equal(h.q('#rist-help-panel').getAttribute('aria-busy'),'false');
});
test('IME and Shift Enter do not accidentally send; normal Enter does',t=>{
 const h=setup(t,'raman'),input=h.q('textarea');input.value='피크 삭제';input.dispatchEvent(new h.w.Event('compositionstart'));
 input.dispatchEvent(new h.w.KeyboardEvent('keydown',{key:'Enter',bubbles:true}));assert.equal(h.requests.length,0);
 input.dispatchEvent(new h.w.Event('compositionend'));input.dispatchEvent(new h.w.KeyboardEvent('keydown',{key:'Enter',shiftKey:true,bubbles:true}));assert.equal(h.requests.length,0);
 input.dispatchEvent(new h.w.KeyboardEvent('keydown',{key:'Enter',bubbles:true}));assert.equal(h.requests[0].payload.context,'RAMAN');
});
test('close keeps the conversation; new conversation cancels and forgets it',t=>{
 const h=setup(t);h.ask('피크 삭제');h.requests[0].respond(h.answer);h.q('[aria-label="도움말 닫기"]').click();assert(h.q('#rist-help-panel').hidden);
 h.q('#rist-help-launcher').click();assert.match(h.q('.rh-log').textContent,/피크 삭제 후/);h.ask('어디 있나요?');assert.equal(h.requests[1].payload.history.length,2);
 const old=h.requests[1];h.q('[aria-label="새 대화"]').click();assert(old.aborted);old.respond({answer:'stale',mode:'llm'});assert(!h.q('.rh-log').textContent.includes('stale'));
 h.ask('보고서 편집');assert.equal(h.requests[2].payload.history.length,0);
});
test('auth/network failures retain the question, cancel clears busy, Esc does not escape to graph',t=>{
 const h=setup(t);h.ask('조회');h.requests[0].respond({},401);assert.match(h.q('.rh-status').textContent,/로그인/);assert.equal(h.q('textarea').value,'조회');
 h.ask('다시 조회');h.requests[1].ontimeout();assert.equal(h.q('textarea').value,'다시 조회');h.ask('중단');h.q('.rh-compose button').click();assert(h.requests[2].aborted);
 let escaped=false;h.w.addEventListener('keydown',()=>escaped=true);h.q('textarea').dispatchEvent(new h.w.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));assert(h.q('#rist-help-panel').hidden);assert(!escaped);
});
test('history and rendered messages stay bounded',t=>{
 const h=setup(t,'tem');for(let i=0;i<24;i++){h.ask('의뢰 조회 '+i);const r=h.requests[i];assert(r.payload.history.length<=6);r.respond(h.answer);}
 assert(h.q('.rh-log').children.length<=32);assert.equal(h.requests[23].payload.context,'TEM');
});

test('clarifying replies without sources remain conversational across three exchanges',t=>{
 const h=setup(t);h.ask('어떻게 해?');h.requests[0].respond({answer:'어떤 실험을 사용 중이신가요?',mode:'llm',kind:'clarify',sources:[]});
 assert.match(h.q('.rh-status').textContent,/이어서/);assert.equal(h.q('summary'),null);
 h.ask('FTIR');h.requests[1].respond(h.answer);h.ask('스택 꺼도 돼?');h.requests[2].respond(h.answer);
 h.ask('그거 끝내려면?');const history=h.requests[3].payload.history;assert.equal(history.length,6);assert.equal(history[0].content,'어떻게 해?');
 assert.equal(history[1].content,'어떤 실험을 사용 중이신가요?');
});

test('long Korean conversations remain within the API body limit',t=>{
 const h=setup(t);for(let i=0;i<5;i++){h.ask('가'.repeat(1000));const r=h.requests[i];assert(Buffer.byteLength(JSON.stringify(r.payload))<24000);r.respond({...h.answer,answer:'나'.repeat(3000)});}
 assert.equal(h.requests[4].payload.history.length,6);for(const turn of h.requests[4].payload.history)assert(turn.content.length<=(turn.role==='user'?300:600));
});
