const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {JSDOM}=require('jsdom'),acorn=require('acorn');
const source=fs.readFileSync(path.join(__dirname,'../app/help_chat.js'),'utf8');
function setup(t,kind='ftir',options={}){
 const dom=new JSDOM('<!doctype html><html><head></head><body><input id="secret" value="DO-NOT-SEND"></body></html>',{url:'http://localhost/'+kind,runScripts:'outside-only'});t.after(()=>dom.window.close());const w=dom.window,requests=[];let session=options.session||'a'.repeat(64);if(options.stored)w.sessionStorage.setItem('rist.help.conversation.v1',options.stored);if(options.blocked)Object.defineProperty(w,'sessionStorage',{get(){throw new Error('storage blocked');}});
 w.XMLHttpRequest=class{open(method,url){this.method=method;this.url=url;}setRequestHeader(){}send(body){if(this.method==='GET'){this.respond({storageKey:session},session?200:401);return;}this.payload=JSON.parse(body);requests.push(this);}abort(){this.aborted=true;}respond(v,status=200){this.status=status;this.responseText=JSON.stringify(v);if(this.onload)this.onload();}};
 w.eval(source);const d=w.document,q=s=>d.querySelector(s);q('#rist-help-launcher').click();
 const answer={answer:'피크 삭제 후 Esc',mode:'llm',sources:[{id:'peak-delete',title:'피크 삭제',text:'클릭 후 Esc'}]};
 return {w,d,q,requests,answer,setSession(value){session=value;},stored(){return w.sessionStorage.getItem('rist.help.conversation.v1');},ask(text){q('textarea').value=text;q('.rh-compose button').click();}};
}
test('ES5, one helper, explicit question only, citations are escaped',t=>{
 acorn.parse(source,{ecmaVersion:5});const h=setup(t);h.w.eval(source);assert.equal(h.d.querySelectorAll('#rist-help-launcher').length,1);
 h.ask('피크 삭제');assert.equal(h.requests.length,1);assert.deepEqual(h.requests[0].payload,{question:'피크 삭제',context:'FTIR',history:[],sessionScope:'a'.repeat(64),screen:{page:'experiment',tools:[],working:false,errorVisible:false}});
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
 const h=setup(t,'tem');for(let i=0;i<24;i++){h.ask('의뢰 조회 '+i);const r=h.requests[i];assert(r.payload.history.length<=20);r.respond(h.answer);}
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
 assert.equal(h.requests[4].payload.history.length,4);for(const turn of h.requests[4].payload.history)assert(turn.content.length<=(turn.role==='user'?300:600));
});

test('recent SSO dialogue survives navigation and reload with references, without self labels',t=>{
 const first=setup(t);first.ask('보고서가 안 나가요');first.requests[0].respond({answer:'보고서 전송에는 사내 SSO 인증이 필요합니다.',mode:'llm',sources:[{id:'sso',title:'사내 SSO 인증',text:'회원정보 관리에서 인증하세요.'}]});
 const next=setup(t,'account',{stored:first.stored()});assert.match(next.q('.rh-log').textContent,/사내 SSO 인증/);assert.equal(next.q('.rh-user .rh-label'),null);
 next.ask('인증 어떻게 받아?');const payload=next.requests[0].payload;assert.equal(payload.context,'GENERAL');assert.equal(payload.history[0].content,'보고서가 안 나가요');assert.deepEqual(payload.history[1].sourceIds,['sso']);assert.match(payload.history[1].content,/SSO/);
});
test('new conversation, logout, expiry and another login cannot reuse previous history',t=>{
 const first=setup(t);first.ask('보고서 전송');first.requests[0].respond(first.answer);const stored=first.stored();
 const other=setup(t,'account',{stored,session:'b'.repeat(64)});assert(!other.q('.rh-log').textContent.includes('피크 삭제 후'));assert.equal(other.stored(),null);
 const expired=JSON.parse(stored);expired.updated-=8*60*60*1000+1;const old=setup(t,'account',{stored:JSON.stringify(expired)});assert.equal(old.stored(),null);
 first.setSession('b'.repeat(64));first.ask('어디서?');assert.equal(first.requests[1].payload.history.length,0);first.requests[1].respond(first.answer);
 const logout=first.d.createElement('button');logout.textContent='로그아웃';first.d.body.appendChild(logout);logout.click();assert.equal(first.stored(),null);
 const same=setup(t,'account',{stored});same.q('[aria-label="새 대화"]').click();assert.equal(same.stored(),null);
});
test('malformed or unavailable session storage does not stop same-page conversation',t=>{
 for(const stored of ['bad',JSON.stringify({scope:'a'.repeat(64),updated:Date.now(),turns:[{role:'assistant',content:'orphan'}]})]){const h=setup(t,'ftir',{stored});assert.equal(h.stored(),null);h.ask('조회');assert.equal(h.requests[0].payload.history.length,0);}
 const h=setup(t,'ftir',{blocked:true});h.ask('보고서 전송');h.requests[0].respond(h.answer);h.ask('어디서?');assert.equal(h.requests[1].payload.history.length,2);
});
test('scope race and authentication failures erase persisted dialogue; long answer keeps its last step',t=>{
 const h=setup(t);h.ask('보고서 전송');h.requests[0].respond({...h.answer,answer:'가'.repeat(2700)+' SSO 인증하세요.'});h.ask('인증은 어떻게?');assert.match(h.requests[1].payload.history[1].content,/SSO 인증하세요/);
 h.requests[1].respond({},409);assert.equal(h.stored(),null);assert.equal(h.q('textarea').value,'인증은 어떻게?');
 h.setSession('');h.ask('다시');assert.equal(h.requests.length,2);assert.match(h.q('.rh-status').textContent,/로그인/);
});

test('closing and reopening during a reply preserves the original in-flight request',t=>{
 const h=setup(t);h.ask('보고서가 안 나가요');const request=h.requests[0];h.q('[aria-label="도움말 닫기"]').click();h.q('#rist-help-launcher').click();assert.equal(h.requests.length,1);assert.equal(h.q('#rist-help-panel').getAttribute('aria-busy'),'true');request.respond(h.answer);assert.match(h.q('.rh-log').textContent,/피크 삭제 후/);assert.equal(h.q('#rist-help-panel').getAttribute('aria-busy'),'false');
});

test('SSO link is clickable, remains on the app origin and survives restored history',t=>{
 const h=setup(t);h.ask('링크를 줘');h.requests[0].respond({...h.answer,links:[{href:'/account#sso-auth',label:'SSO 인증 화면 열기'}]});
 const link=h.q('.rh-links a');assert.equal(link.href,'http://localhost/account#sso-auth');assert.equal(link.textContent,'SSO 인증 화면 열기');assert.equal(link.getAttribute('target'),null);
 const next=setup(t,'account',{stored:h.stored()});assert.equal(next.q('.rh-links a').href,link.href);
});
test('external, action, script and forged stored links are never made clickable',t=>{
 const h=setup(t);h.ask('링크');h.requests[0].respond({...h.answer,links:[
  {label:'bad',href:'javascript:alert(1)'},{label:'bad',href:'//attacker.invalid/'},{label:'bad',href:'https://attacker.invalid/'},{label:'bad',href:'/api/v1/auth/logout'}]});
 assert.equal(h.q('.rh-links a'),null);const data=JSON.parse(h.stored());data.turns[1].reply.links=[{label:'bad',href:'/account?returnTo=https://attacker.invalid/'},{label:'<img src=x>',href:'/account'}];
 const restored=setup(t,'account',{stored:JSON.stringify(data)});assert.equal(restored.q('.rh-links').children.length,1);assert.equal(restored.q('.rh-links a').textContent,'<img src=x>');assert.equal(restored.q('img'),null);
});

test('verified navigation guidance is not mislabeled as a failed LLM connection',t=>{
 const h=setup(t);h.ask('바로 가고 싶어');h.requests[0].respond({...h.answer,mode:'navigation',kind:'navigation',links:[{label:'SSO 인증 화면 열기',href:'/account#sso-auth'}]});
 assert.equal(h.q('.rh-message:last-child .rh-label').textContent,'바로가기 안내');assert.match(h.q('.rh-status').textContent,/바로가기 버튼/);assert(!h.q('.rh-status').textContent.includes('연결 확인 필요'));
});

test('fresh FTIR stage and graph mode exclude file names, values and stale report controls',t=>{
 const h=setup(t);h.d.body.setAttribute('data-rist-spectrum-step','2');
 h.d.body.insertAdjacentHTML('beforeend',`<span class="ftir-file-item">SECRET.DPT</span><div class="rist-interaction-status" data-mode="peak-delete"></div><div class="rist-ftir-stack-control"><button class="rist-ftir-stack-button is-active">stack</button></div><div id="sw-graph-list"><article class="sw-card sw-active"><label><input type="checkbox" checked></label><b>SECRET sample</b></article><article class="sw-card"><label><input type="checkbox"></label></article></div><div class="rist-legend-edit-panel" hidden>SECRET</div>`);
 h.ask('이 화면 설명');let s=h.requests[0].payload.screen;
 assert.equal(s.stage,'graph');assert.equal(s.mode,'peak-delete');assert.equal(s.stack,true);assert.equal(s.rawFiles,1);assert.equal(s.savedGraphs,2);assert.equal(s.selectedGraphs,1);assert.equal(s.activeGraph,1);assert.deepEqual(s.tools,[]);assert(!JSON.stringify(h.requests[0].payload).includes('SECRET'));
 h.requests[0].respond(h.answer);h.d.body.setAttribute('data-rist-spectrum-step','3');h.ask('지금 화면은?');s=h.requests[1].payload.screen;assert.equal(s.stage,'report');assert.equal(s.mode,undefined);assert.equal(s.stack,undefined);
});
test('Raman ratio, actual active step and hidden popup detection',t=>{
 const h=setup(t,'raman');h.d.body.setAttribute('data-rist-spectrum-step','2');
 h.d.body.insertAdjacentHTML('beforeend','<div id="raman-plot"></div><div class="rist-interaction-status" data-mode="ratio"></div><div class="rist-ratio-selection"></div><div style="display:none"><div class="rist-legend-edit-panel"></div></div><span class="raman-file-chip">secret.txt</span>');h.q('#raman-plot')._ristRamanRatioStage='denominator';h.ask('다음에 뭘?');const s=h.requests[0].payload.screen;assert.equal(s.ratioStage,'denominator');assert.equal(s.rawFiles,1);assert.deepEqual(s.tools,['ratio']);
});
test('same-origin workflow editor reads current page only and ignores arbitrary frames',t=>{
 const h=setup(t);h.d.body.setAttribute('data-rist-spectrum-step','3');
 h.d.body.insertAdjacentHTML('beforeend','<iframe id="sw-report-editor" src="/api/v1/ftir/report/jobs/abc/edit"></iframe>');
 const doc=h.q('iframe').contentDocument;doc.open();doc.write('<body><select id="edit-page"><option>PRIVATE title</option><option selected>PRIVATE slide</option></select><div id="page-thumbnails"><button aria-pressed="true"></button></div><button id="canvas-toggle" aria-pressed="true"></button><div id="canvas-tools"></div><div class="rist-task-progress is-running"><p id="status"></p></div><a id="download" aria-disabled="true"></a><input value="DO-NOT-SEND"><button id="send" disabled></button></body>');doc.close();
 h.ask('이 화면에서 무엇을?');const s=h.requests[0].payload.screen;assert.equal(s.pptPages,2);assert.equal(s.pptPage,2);assert.equal(s.selectedPages,1);assert.equal(s.freeEdit,true);assert.equal(s.working,true);assert.equal(s.downloadReady,false);assert.equal(s.sendReady,false);assert(!JSON.stringify(s).includes('PRIVATE'));assert.match(h.q('.rh-context').textContent,/PPT 2페이지/);
 h.requests[0].respond(h.answer);h.q('iframe').hidden=true;h.ask('이 화면');assert.equal(h.requests[1].payload.screen.pptPage,undefined);
 h.requests[1].respond(h.answer);h.q('iframe').hidden=false;h.q('iframe').src='https://untrusted.invalid/edit';h.ask('이 화면');assert.equal(h.requests[2].payload.screen.pptPage,undefined);
});
test('TEM editor and XRD stages use native selection without copying sample ids',t=>{
 for(const kind of ['api/v1/tem/report/jobs/abc/edit','api/v1/xrd/workbench/report.html']){
  const h=setup(t,kind);h.d.body.setAttribute('data-step','report');
  h.d.body.insertAdjacentHTML('beforeend','<a class="shellStep" aria-current="step" data-step="save"></a><button class="sectionNav active" data-tab="private-sample"></button><select id="ppt-page"><option selected>private</option></select><a id="download" href="/SECRET">download</a><div class="error" id="status">private stack trace</div>');
  h.ask('지금 화면');const s=h.requests[0].payload.screen;assert.equal(s.stage,kind.includes('/xrd/')?'save':'report');assert.equal(s.pptPage,1);assert.equal(s.downloadReady,true);assert.equal(s.errorVisible,true);assert(!JSON.stringify(s).includes('private'));if(kind.includes('/xrd/'))assert.equal(s.tab,'sample');
 }
});
test('account reports only SSO control presence and never credentials',t=>{
 const h=setup(t,'account');h.d.body.insertAdjacentHTML('beforeend','<form id="sso-form"><input id="sso-password" value="PRIVATE PASSWORD"></form>');h.ask('지금 화면');assert.equal(h.requests[0].payload.screen.ssoForm,true);assert(!JSON.stringify(h.requests[0].payload).includes('PRIVATE'));
});

test('TEM failure indicator excludes error text and is not working',t=>{
 const h=setup(t,'tem');h.d.body.insertAdjacentHTML('beforeend','<form id="ahn-form" aria-busy="false"></form><div id="ahn-progress" class="is-visible is-error">PRIVATE ERROR</div>');
 h.ask('현재 화면');const s=h.requests[0].payload.screen;assert.equal(s.errorVisible,true);assert.equal(s.working,false);assert(!JSON.stringify(s).includes('PRIVATE'));
});
