(function () {
  'use strict';
  var data=null, filter='', visible=8, generation=0, busy=false;
  var labels={FTIR:'FT-IR',RAMAN:'Raman',XRD:'XRD',TEM:'TEM'};
  var statuses={ready:'자료 등록',queued:'대기 중',running:'처리 중',completed:'생성 완료',failed:'생성 실패',interrupted:'중단 확인',PENDING:'전송 대기',PROCESSING:'전송 중',RETRY_WAIT:'재시도 대기',FAILED:'전송 실패',CANCELLED:'전송 취소',OPEN:'VOC 접수',IN_PROGRESS:'VOC 조치 중',RESOLVED:'조치 완료 · 확인 대기'};
  function $(id){return document.getElementById(id);}
  function node(tag,parent,text,className){var n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(className)n.className=className;if(parent)parent.appendChild(n);return n;}
  function empty(parent,text){parent.textContent='';node('p',parent,text,'empty');}
  function badge(parent,status){return node('span',parent,statuses[status]||'상태 확인','status '+(statuses[status]?status:''));}
  function safeLink(value){return typeof value==='string'&&/^\/(?!\/)/.test(value)&&!/[\\\x00-\x20]/.test(value)?value:'/';}
  function date(value){var d=new Date(value);if(isNaN(d.getTime()))return '';d=new Date(d.getTime()+9*3600000);return d.getUTCFullYear()+'.'+pad(d.getUTCMonth()+1)+'.'+pad(d.getUTCDate())+' '+pad(d.getUTCHours())+':'+pad(d.getUTCMinutes());}
  function pad(n){return n<10?'0'+n:String(n);}
  function sameDay(a,b){return date(a).slice(0,10)===date(b).slice(0,10);}
  function scroll(id){var n=$(id);n.scrollIntoView();}
  function notice(text){$('workspace-notice').textContent=text;$('workspace-notice').hidden=!text;}
  function recent(){
    var host=$('workspace-recent');host.textContent='';if(!data)return;
    var project=$('workspace-project-filter').value,query=$('workspace-search').value.toLowerCase().trim();
    var rows=data.recent.filter(function(r){
      return (!project||project===r.project)&&(!query||(r.title+' '+r.requestNumber+' '+labels[r.project]).toLowerCase().indexOf(query)!==-1)&&
        (!filter||(filter==='active'&&(r.status==='queued'||r.status==='running'))||(filter==='completedToday'&&r.status==='completed'&&sameDay(r.completedAt,data.generatedAt))||(filter==='failed'&&(r.status==='failed'||r.status==='interrupted')));
    });
    $('recent-count').textContent=rows.length+'건';$('workspace-more').hidden=rows.length<=visible;
    $('workspace-filter-state').hidden=!filter;$('workspace-filter-state').firstElementChild.textContent={active:'진행 중 작업',completedToday:'오늘 완료한 보고서',failed:'확인이 필요한 작업'}[filter]||'';
    Array.prototype.forEach.call(document.querySelectorAll('[data-summary]'),function(b){var selected=b.getAttribute('data-summary')===filter;b.classList.toggle('selected',selected);if(b.hasAttribute('aria-pressed'))b.setAttribute('aria-pressed',String(selected));});
    if(!rows.length){empty(host,data.unavailable.length?'조회된 작업이 없습니다. 상단의 조회 상태를 확인하세요.':(filter||query||project?'조건에 맞는 작업이 없습니다.':'아직 보관 중인 작업이 없습니다. 위에서 실험을 선택해 시작하세요.'));return;}
    var table=node('table',host,undefined,'recent-table');node('caption',table,'최근 작업 목록','sr-only');
    var header=node('tr',node('thead',table));
    ['실험','작업명 / 의뢰번호','최근 변경','상태',''].forEach(function(label){var th=node('th',header,label);th.scope='col';if(!label)node('span',th,'작업 열기','sr-only');});
    var body=node('tbody',table);
    rows.slice(0,visible).forEach(function(r){
      var row=node('tr',body,undefined,'recent-row');node('span',node('td',row,undefined,'row-project'),labels[r.project]||r.project,'project-pill '+r.project);
      var content=node('td',row,undefined,'row-content');node('div',content,r.title,'row-title');
      node('div',content,r.requestNumber?'의뢰 '+r.requestNumber:'의뢰번호 미입력','row-meta');
      var changed=node('time',node('td',row,undefined,'row-date'),date(r.updatedAt));changed.setAttribute('datetime',r.updatedAt);
      badge(node('td',row,undefined,'row-status'),r.status);
      var end=node('td',row,undefined,'row-end');
      if(r.href){var link=node('a',end,(r.action||'작업 열기')+' →');link.href=safeLink(r.href);link.setAttribute('aria-label',r.title+' · '+(r.action||'작업 열기'));}
    });
  }
  function alertRow(host,title,status,href,description){var a=node('a',host,undefined,'alert-row');a.href=safeLink(href);badge(a,status);node('div',a,title,'row-title');if(description)node('p',a,description);return a;}
  function render(){
    var user=data.user,admin=!!user&&Array.isArray(user.roles)&&user.roles.indexOf('ADMIN')!==-1;
    $('workspace-account-actions').hidden=!user;$('workspace-admin-link').hidden=!admin;
    $('workspace-greeting').textContent=user?user.displayName+'님의 보관 작업':'회원 인증이 꺼진 환경입니다. 표시되는 작업 범위를 확인하세요.';
    $('workspace-sso').hidden=!user;$('workspace-sso').textContent=user&&user.ssoRecentlyAuthenticated?'SSO 인증 유효 · 인증정보 확인 →':'전송 전 SSO 인증이 필요합니다 →';
    var select=$('workspace-project-filter'),chosen=select.value;select.textContent='';node('option',select,'전체 실험').value='';
    data.projects.forEach(function(p){node('option',select,labels[p]||p).value=p;});select.value=data.projects.indexOf(chosen)!==-1?chosen:'';
    Array.prototype.forEach.call(document.querySelectorAll('[data-project]'),function(card){card.hidden=data.projects.indexOf(card.getAttribute('data-project'))===-1;});
    $('workspace-no-permission').hidden=data.projects.length>0;
    ['active','completedToday','pendingTransfers'].forEach(function(k){$('count-'+k).textContent=data.counts[k]==null||((k==='active'||k==='completedToday')&&data.unavailable.length)?'—':String(data.counts[k]);});
    var attention=data.counts.failed+(data.counts.failedTransfers||0)+(data.counts.voc||0);
    var incomplete=data.unavailable.length||data.counts.failedTransfers==null||data.counts.voc==null;
    $('count-attention').textContent=incomplete?(attention?attention+'+':'—'):String(attention);
    $('count-attention').title=incomplete?'일부 항목은 조회되지 않았습니다. 확인된 건수만 표시합니다.':'작업 실패, 전송 실패, 확인할 VOC 합계';
    var warning=data.warnings.slice();if(data.total>data.recent.length)warning.push('최근 '+data.recent.length+'개 작업만 표시합니다. 전체 이력은 각 실험 화면에서 확인하세요.');
    if(!user)warning.push('회원 인증 비활성 환경에서는 개인별 VOC와 관리자 현황을 표시하지 않습니다.');notice(warning.join('\n'));
    $('workspace-updated').textContent='조회 '+date(data.generatedAt);recent();
    var alerts=$('workspace-attention');alerts.textContent='';
    data.recent.filter(function(r){return r.status==='failed'||r.status==='interrupted';}).slice(0,3).forEach(function(r){alertRow(alerts,r.title,r.status,r.href,'해당 실험 화면에서 진행 상태와 오류를 확인하세요.');});
    data.transfers.filter(function(r){return r.status==='FAILED';}).slice(0,2).forEach(function(r){alertRow(alerts,r.title,r.status,r.href,'전송 상태를 확인한 후 조치하세요.');});
    if(data.voc)data.voc.items.forEach(function(v){alertRow(alerts,v.title,v.status,v.href,labels[v.project]+' · '+(admin?'실험자의 요청을 확인하세요.':'조치 내용을 확인하고 게시판에서 확인 완료를 표시하세요.'));});
    if(!alerts.childNodes.length)empty(alerts,incomplete?'일부 현황을 조회할 수 없습니다. 새로고침으로 다시 확인하세요.':'지금 확인할 항목이 없습니다.');
    var queue=$('workspace-transfers');queue.textContent='';
    if(!data.transferAvailable)empty(queue,'전송 상태를 조회할 수 없습니다. 보고서 검토 화면에서 확인하세요.');
    else if(!data.transfers.length)empty(queue,'조회 가능한 작업에 대기·실패한 전송이 없습니다.');
    else data.transfers.forEach(function(r){alertRow(queue,r.title,r.status,r.href);});
    $('workspace-admin').hidden=!admin;var metrics=$('workspace-admin-metrics');metrics.textContent='';
    if(admin){
      if(!data.admin)empty(metrics,'운영 현황을 조회하지 못했습니다. 운영 관리에서 확인하세요.');
      else [['회원 승인 대기',data.admin.pendingUsers+'명'],['보관 보고서',data.admin.reports+'건'],['LIMS 전송 실패',data.admin.failedTransfers+'건'],['저장 볼륨 여유',(data.admin.diskFreeBytes/1073741824).toFixed(1)+' GB']].forEach(function(v){var box=node('div',metrics,undefined,'admin-metric');node('span',box,v[0]);node('strong',box,v[1]);});
    }
  }
  function clearPrivate(){
    data=null;$('workspace-account-actions').hidden=true;$('workspace-admin').hidden=true;$('workspace-sso').hidden=true;
    $('workspace-admin-metrics').textContent='';$('workspace-greeting').textContent='보관 중인 작업과 보고서 전송 현황';
    ['active','completedToday','pendingTransfers','attention'].forEach(function(k){$('count-'+k).textContent='—';});
    ['workspace-recent','workspace-attention','workspace-transfers'].forEach(function(id){empty($(id),'현황을 불러오지 못했습니다. 새로고침으로 다시 확인하세요.');});
    $('recent-count').textContent='';$('workspace-more').hidden=true;$('workspace-updated').textContent='';
  }
  function load(){
    if(busy)return;busy=true;var run=++generation,done=false,controller=window.AbortController?new AbortController():null;
    $('workspace-refresh').disabled=true;
    function end(error,payload){
      if(done||run!==generation)return;done=true;window.clearTimeout(timer);busy=false;$('workspace-refresh').disabled=false;
      if(error){clearPrivate();notice(error);return;}data=payload;render();
    }
    var timer=window.setTimeout(function(){end('조회가 지연되고 있습니다. 잠시 후 새로고침해 주세요. 실험 화면은 계속 이용할 수 있습니다.');if(controller)controller.abort();},15000);
    var options={credentials:'same-origin',headers:{Accept:'application/json'}};if(controller)options.signal=controller.signal;
    fetch('/api/v1/workspace/dashboard',options).then(function(response){
      if(response.status===401||response.status===403)throw new Error('로그인 상태 또는 이용 권한을 확인해 주세요. 다시 로그인한 후 이용하세요.');
      if(!response.ok)throw new Error('작업 현황을 불러오지 못했습니다. 새로고침으로 다시 확인하세요.');return response.json();
    }).then(function(payload){end(null,payload);}).catch(function(error){end(error.message||'작업 현황 조회에 실패했습니다.');});
  }
  $('workspace-refresh').onclick=load;
  ['workspace-project-filter','workspace-search'].forEach(function(id){$(id).addEventListener(id==='workspace-search'?'input':'change',function(){visible=8;recent();});});
  $('workspace-more').onclick=function(){visible+=8;recent();};
  $('workspace-filter-clear').onclick=function(){filter='';visible=8;recent();};
  Array.prototype.forEach.call(document.querySelectorAll('[data-summary]'),function(b){b.onclick=function(){var key=b.getAttribute('data-summary');if(key==='transfers')scroll('transfers-panel');else if(key==='attention')scroll('attention-panel');else{filter=filter===key?'':key;visible=8;recent();scroll('recent-panel');}};});
  $('workspace-logout').onclick=function(){
    var b=this;if(b.disabled)return;b.disabled=true;generation++;
    fetch('/api/v1/auth/logout',{method:'POST',credentials:'same-origin',headers:{'X-Requested-With':'RIST-Project'}}).then(function(response){
      if(!response.ok)throw new Error('logout failed');clearPrivate();window.location.href='/login';
    }).catch(function(){b.disabled=false;busy=false;$('workspace-refresh').disabled=false;notice('로그아웃하지 못했습니다. 다시 시도하세요.');});
  };
  load();
}());
