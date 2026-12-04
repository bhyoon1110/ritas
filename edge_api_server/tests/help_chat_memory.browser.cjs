// Same-tab history, login isolation, and live SSO follow-up; isolated preview only.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('playwright');const origin=process.env.RIST_HELP_ORIGIN,output=process.env.RIST_HELP_ARTIFACTS;
assert(/^http:\/\/127\.0\.0\.1:\d+$/.test(origin));fs.mkdirSync(output,{recursive:true});
(async()=>{const browser=await chromium.launch({headless:true,executablePath:'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
try{for(const version of ['144.0.0.0 Supermium/144.0','49.0.2623.75']){
 const c=await browser.newContext({viewport:{width:1280,height:900},userAgent:'Mozilla/5.0 Chrome/'+version+' Safari/537.36'}),p=await c.newPage();p.setDefaultTimeout(60000);p.on('dialog',d=>d.accept());
 const errors=[];p.on('pageerror',e=>errors.push(e.message));let sent;
 p.on('request',r=>{if(r.url().endsWith('/api/v1/help/chat'))sent=r.postDataJSON();});
 const launch=p.locator('#rist-help-launcher'),input=p.getByLabel('사용법 질문',{exact:true}),button=p.getByRole('button',{name:'질문 보내기',exact:true});
 async function open(url){await p.goto(origin+url);assert.equal(new URL(p.url()).pathname,url);await launch.click();try{await button.waitFor({timeout:15000});}catch(e){console.error('OPEN FAILED',url,await p.locator('#rist-help-panel').evaluate(n=>({html:n.outerHTML,rect:n.getBoundingClientRect().toJSON()})),errors);await p.screenshot({path:path.join(output,'failure.png')});throw e;}}
 async function ask(text){await input.fill(text);const result=p.waitForResponse(r=>r.url().endsWith('/api/v1/help/chat')&&r.request().method()==='POST');await button.click();const response=await result;assert.equal(response.status(),200);const reply=await response.json();await button.waitFor();assert.equal(reply.mode,'llm');return reply;}
 await open('/ftir');let reply=await ask('보고서가 안 나가는데 SSO 인증이 필요하다고 떠');assert(reply.sources.some(s=>s.id==='sso'));
 // Rust preview redirects /account to login by design; serve an account shell,
 // using its real protected help endpoints and shared assets for this fixture only.
 await p.route('**/account',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:'<html><head><meta charset="utf-8"><script defer src="/assets/help_chat.js"></script><link rel="stylesheet" href="/assets/help_chat.css"></head><body><h1>내 계정</h1><button id="logout">로그아웃</button></body></html>'}));
 await open('/account');assert.match(await p.locator('.rh-log').textContent(),/SSO/);reply=await ask('인증 어떻게 받아?');assert(sent.history.length>=2);assert.equal(sent.context,'GENERAL');assert(reply.sources.some(s=>s.id==='sso'));assert.match(reply.answer,/회원정보|내 계정|보고서 전송 인증/);assert(!/어떤 인증|무슨 인증/.test(reply.answer));
 await p.reload();await launch.click();await button.waitFor();assert.match(await p.locator('.rh-log').textContent(),/인증 어떻게 받아/);
 reply=await ask('아이디 비밀번호 칸이 없어');assert(reply.sources.some(s=>s.id==='sso'));assert.match(reply.answer,/연결|재인증|관리자|HTTPS/);
 assert.equal(await p.locator('.rh-user .rh-label').count(),0);
 await p.screenshot({path:path.join(output,'sso-'+version.slice(0,2)+'.png')});
 await p.locator('#logout').click();assert.equal(await p.evaluate(()=>sessionStorage.getItem('rist.help.conversation.v1')),null);
 // Restore a stale session via storage: verified scope must discard it.
 await p.evaluate(()=>sessionStorage.setItem('rist.help.conversation.v1',JSON.stringify({scope:'0'.repeat(64),updated:Date.now(),turns:[{role:'user',content:'PRIVATE OLD LOGIN'},{role:'assistant',content:'PRIVATE OLD REPLY'}]})));
 await p.reload();await launch.click();await button.waitFor();assert(!/PRIVATE OLD/.test(await p.locator('.rh-log').textContent()));assert.deepEqual(errors,[]);
 console.log(version+': real SSO follow-up, account navigation, reload, logout and session isolation passed');await c.close();
}}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
