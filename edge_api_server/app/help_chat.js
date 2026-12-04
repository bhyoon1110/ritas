/* Floating read-only usage helper. No screen contents or report data are collected. ES5. */
(function () {
  'use strict';
  if (document.getElementById('rist-help-launcher')) return;
  // A workflow iframe uses the helper on the surrounding experiment page.
  try { if (window.parent !== window && window.parent.document.getElementById('rist-help-launcher')) return; } catch (_) {}
  var launcher, panel, log, input, send, status, head, contextLabel, xhr=null, pending=false, composing=false, transcript=[], position=null, drag=null;
  var key='rist.help.position.v1', context='GENERAL';
  var names={GENERAL:'공통 사용법',FTIR:'FTIR 사용법',RAMAN:'RAMAN 사용법',TEM:'TEM·STEM·EDS 사용법',XRD:'XRD 사용법'};
  function el(tag,parent,cls,text){var node=document.createElement(tag);if(cls)node.className=cls;if(text!==undefined)node.textContent=text;if(parent)parent.appendChild(node);return node;}
  function button(parent,text,label,fn){var b=el('button',parent,'',text);b.type='button';b.title=label;b.setAttribute('aria-label',label);b.onclick=fn;return b;}
  function currentContext(){var p=location.pathname.toLowerCase();return /(?:^|\/)ftir(?:\/|$)/.test(p)?'FTIR':/(?:^|\/)raman(?:\/|$)/.test(p)?'RAMAN':/(?:^|\/)tem(?:\/|$)/.test(p)?'TEM':/(?:^|\/)xrd(?:\/|$)/.test(p)?'XRD':'GENERAL';}
  function bounds(){var vv=window.visualViewport;return {w:vv?vv.width:window.innerWidth,h:vv?vv.height:window.innerHeight,x:vv?vv.offsetLeft:0,y:vv?vv.offsetTop:0};}
  function place(){
    if(!panel||panel.hidden)return;var v=bounds();panel.style.width=Math.min(380,v.w-16)+'px';panel.style.height=Math.min(530,v.h-16)+'px';
    var w=panel.offsetWidth,h=panel.offsetHeight,p=position||{x:v.w-w-18,y:v.h-h-82};
    panel.style.left=Math.max(v.x+8,Math.min(v.x+v.w-w-8,p.x))+'px';panel.style.top=Math.max(v.y+8,Math.min(v.y+v.h-h-8,p.y))+'px';
  }
  function remember(){try{if(position)sessionStorage.setItem(key,JSON.stringify(position));else sessionStorage.removeItem(key);}catch(_) {}}
  function resetPosition(){position=null;remember();place();}
  function message(text,user,reply){
    var box=el('div',log,'rh-message'+(user?' rh-user':''));el('span',box,'rh-label',user?'나':reply&&reply.mode==='llm'?'로컬 LLM · 도움말 기반 안내':'기본 도움말');el('span',box,'',text);
    if(reply&&Array.isArray(reply.sources))reply.sources.slice(0,4).forEach(function(source){
      if(!source||typeof source.title!=='string'||typeof source.text!=='string')return;
      var details=el('details',box,'rh-sources');el('summary',details,'','참고: '+source.title);el('p',details,'',source.text);
    });
    while(log.children.length>32)log.removeChild(log.firstChild);log.scrollTop=log.scrollHeight;
  }
  function ready(){pending=false;xhr=null;send.textContent='보내기';send.setAttribute('aria-label','질문 보내기');input.disabled=false;panel.setAttribute('aria-busy','false');}
  function cancel(){if(xhr){xhr.onload=xhr.onerror=xhr.ontimeout=null;xhr.abort();}ready();status.textContent='질문을 취소했습니다.';}
  function ask(text){
    if(pending)return;var question=String(text===undefined?input.value:text).trim();if(!question){input.focus();return;}
    if(question.length>1000){status.textContent='질문을 1000자 이내로 입력하세요.';return;}
    context=currentContext();contextLabel.textContent=names[context]+' · 사용법 자료를 찾아 안내합니다';
    var history=transcript.slice(-6).map(function(t){return {role:t.role,content:t.content.slice(0,t.role==='assistant'?600:300)};});
    message(question,true);input.value='';pending=true;send.textContent='취소';send.setAttribute('aria-label','답변 요청 취소');panel.setAttribute('aria-busy','true');status.textContent='이전 대화와 사용법을 읽고 답변하는 중…';
    xhr=new XMLHttpRequest();xhr.open('POST','/api/v1/help/chat',true);xhr.setRequestHeader('Content-Type','application/json');xhr.setRequestHeader('X-Requested-With','RIST-Help');xhr.timeout=60000;
    xhr.onload=function(){var response,code=xhr.status;try{response=JSON.parse(xhr.responseText);}catch(_){}ready();
      if(code>=200&&code<300&&response&&typeof response.answer==='string'){
        transcript.push({role:'user',content:question},{role:'assistant',content:response.answer});transcript=transcript.slice(-6);
        message(response.answer,false,response);status.textContent=response.mode==='llm'?(response.kind==='clarify'?'추가 정보를 알려주시면 이어서 안내하겠습니다.':response.sources&&response.sources.length?'답변 완료 · 아래 참고 도움말에서 확인하세요.':'이어서 질문해 주세요.'):response.reason==='busy'?'대화형 안내가 사용 중입니다. 잠시 후 다시 질문해 주세요.':'대화형 안내 연결 확인 필요 · 기본 도움말 안내';
      }else{input.value=question;status.textContent=code===401?'로그인 상태를 확인한 뒤 다시 질문하세요.':code===400||code===413||code===422?'질문 내용을 줄인 뒤 다시 보내 주세요.':'도움말 연결에 실패했습니다. 잠시 후 다시 보내 주세요.';}
    };
    xhr.onerror=xhr.ontimeout=function(){ready();input.value=question;status.textContent='응답이 지연되거나 연결이 끊겼습니다. 잠시 후 다시 보내 주세요.';};
    xhr.send(JSON.stringify({question:question,context:context,history:history}));
  }
  function close(){panel.hidden=true;launcher.setAttribute('aria-expanded','false');if(panel.contains(document.activeElement))launcher.focus();}
  function clear(){if(pending)cancel();transcript=[];log.textContent='';welcome();status.textContent='대화를 새로 시작합니다.';input.value='';input.focus();}
  function welcome(){
    message('버튼 위치나 작업 순서를 물어보세요. 현재 화면에 맞는 도움말을 찾아 안내합니다. 대화는 이 화면을 떠나거나 새 대화를 시작하면 지워집니다.',false);
    var prompts=el('div',log,'rh-prompts');['어떤 순서로 작업하나요?',context==='XRD'?'상매칭 이미지는 어떻게 넣나요?':context==='TEM'?'폴더 업로드 후 보고서는 어떻게 만드나요?':'피크를 삭제하려면 어떻게 하나요?','보고서 미리보기에서 수정하려면?','의뢰번호를 어떻게 조회하나요?'].forEach(function(q){button(prompts,q,q,function(){ask(q);});});
  }
  function endDrag(cancelled){
    if(!drag)return;document.body.style.cursor=drag.cursor;if(drag.shield.parentNode)drag.shield.parentNode.removeChild(drag.shield);
    position=cancelled?drag.previous:{x:parseFloat(panel.style.left),y:parseFloat(panel.style.top)};drag=null;remember();place();
  }
  function startDrag(e){
    if(e.target.tagName==='BUTTON'||e.target.closest&&e.target.closest('button')||e.type==='mousedown'&&e.button!==0||e.touches&&e.touches.length!==1)return;
    var pt=e.touches?e.touches[0]:e,r=panel.getBoundingClientRect();e.preventDefault();head.focus();
    var shield=el('div',document.body);shield.style.cssText='position:fixed;left:0;right:0;top:0;bottom:0;z-index:1702;cursor:move;touch-action:none;background:transparent';
    drag={x:pt.clientX,y:pt.clientY,left:r.left,top:r.top,previous:position,shield:shield,cursor:document.body.style.cursor,touch:pt.identifier};document.body.style.cursor='move';
  }
  function move(e){if(!drag)return;var pt=e.touches?e.touches[0]:e;if(!pt)return;e.preventDefault();position={x:drag.left+pt.clientX-drag.x,y:drag.top+pt.clientY-drag.y};place();}
  function create(){
    context=currentContext();panel=el('div',document.body);panel.id='rist-help-panel';panel.hidden=true;panel.setAttribute('role','dialog');panel.setAttribute('aria-label','RITAS 사용법 도우미');panel.setAttribute('aria-modal','false');
    head=el('div',panel,'rh-head');head.tabIndex=0;head.title='끌어서 이동 · 방향키로 이동 · Home: 기본 위치';head.setAttribute('aria-label','채팅창 이동');el('span',head,'rh-title','RITAS 사용법 도우미');
    button(head,'↻','새 대화',clear);button(head,'⌂','채팅창 기본 위치',resetPosition);button(head,'×','도움말 닫기',close);
    contextLabel=el('div',panel,'rh-context',names[context]+' · 사용법 자료를 찾아 안내합니다');
    log=el('div',panel,'rh-log');log.setAttribute('role','log');log.setAttribute('aria-label','도움말 대화');
    status=el('div',panel,'rh-status');status.setAttribute('role','status');status.setAttribute('aria-live','polite');
    var form=el('form',panel,'rh-compose');input=el('textarea',form);input.maxLength=1000;input.placeholder='예: 피크 라벨을 삭제하려면?';input.setAttribute('aria-label','사용법 질문');
    send=button(form,'보내기','질문 보내기',function(){if(pending)cancel();else ask();});form.onsubmit=function(e){e.preventDefault();ask();};
    el('div',panel,'rh-tip','Enter: 보내기 · Shift+Enter: 줄바꿈 · 제목을 끌어 이동');
    input.addEventListener('compositionstart',function(){composing=true;});input.addEventListener('compositionend',function(){composing=false;});
    input.onkeydown=function(e){if((e.key==='Enter'||e.keyCode===13)&&!e.shiftKey&&!composing&&!e.isComposing&&e.keyCode!==229){e.preventDefault();ask();}};
    panel.addEventListener('keydown',function(e){if(e.key==='Escape'||e.keyCode===27){e.stopPropagation();e.preventDefault();if(drag)endDrag(true);else close();}});
    head.onkeydown=function(e){if(e.target!==head)return;var n=e.shiftKey?50:20,r=panel.getBoundingClientRect(),x=r.left,y=r.top;
      if(e.key==='Home'||e.keyCode===36){e.preventDefault();resetPosition();return;}
      if(e.key==='ArrowLeft'||e.keyCode===37)x-=n;else if(e.key==='ArrowRight'||e.keyCode===39)x+=n;else if(e.key==='ArrowUp'||e.keyCode===38)y-=n;else if(e.key==='ArrowDown'||e.keyCode===40)y+=n;else return;
      e.preventDefault();position={x:x,y:y};place();position={x:parseFloat(panel.style.left),y:parseFloat(panel.style.top)};remember();};
    head.addEventListener('mousedown',startDrag);head.addEventListener('touchstart',startDrag,false);
    document.addEventListener('mousemove',move);document.addEventListener('mouseup',function(){endDrag(false);});
    var touch=false;try{var probe=Object.defineProperty({},'passive',{get:function(){touch={passive:false};}});window.addEventListener('rh-probe',move,probe);window.removeEventListener('rh-probe',move,probe);}catch(_){}
    document.addEventListener('touchmove',move,touch);document.addEventListener('touchend',function(){endDrag(false);});document.addEventListener('touchcancel',function(){endDrag(true);});
    window.addEventListener('blur',function(){endDrag(true);});welcome();
  }
  launcher=button(document.body,'?','사용법 도우미 열기',function(){if(!panel)create();if(!panel.hidden){close();return;}panel.hidden=false;place();launcher.setAttribute('aria-expanded','true');input.focus();});
  launcher.id='rist-help-launcher';launcher.setAttribute('aria-expanded','false');launcher.setAttribute('aria-controls','rist-help-panel');
  try{var saved=JSON.parse(sessionStorage.getItem(key));if(saved&&isFinite(saved.x)&&isFinite(saved.y))position={x:Number(saved.x),y:Number(saved.y)};}catch(_){}
  window.addEventListener('resize',function(){endDrag(true);place();});if(window.visualViewport)window.visualViewport.addEventListener('resize',place);
}());
