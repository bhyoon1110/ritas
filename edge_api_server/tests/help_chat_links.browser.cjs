// Verify real Gemma follow-ups and actual shortcut navigation on isolated fixtures.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('playwright');const origin=process.env.RIST_HELP_ORIGIN,output=process.env.RIST_HELP_ARTIFACTS;
assert(/^http:\/\/127\.0\.0\.1:\d+$/.test(origin));fs.mkdirSync(output,{recursive:true});
(async()=>{const browser=await chromium.launch({headless:true,executablePath:'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
try{for(const version of ['144.0.0.0 Supermium/144.0','49.0.2623.75']){
 const c=await browser.newContext({viewport:{width:1280,height:900},userAgent:'Mozilla/5.0 Chrome/'+version+' Safari/537.36'}),p=await c.newPage();p.setDefaultTimeout(60000);p.on('dialog',d=>d.accept());const errors=[];p.on('pageerror',e=>errors.push(e.message));
 const input=p.getByLabel('사용법 질문',{exact:true}),send=p.getByRole('button',{name:'질문 보내기',exact:true});
 async function ask(question){await input.fill(question);const wait=p.waitForResponse(r=>r.url().endsWith('/api/v1/help/chat')&&r.request().method()==='POST');await send.click();const response=await wait;assert.equal(response.status(),200);const reply=await response.json();await send.waitFor();assert(['llm','navigation'].includes(reply.mode));assert(reply.links.some(l=>l.href==='/account#sso-auth'));return reply;}
 await p.goto(origin+'/ftir');await p.locator('#rist-help-launcher').click();await send.waitFor();await ask('사내 SSO 인증을 어떻게 받아?');const reply=await ask('링크를 줘');assert(reply.sources.some(s=>s.id==='sso'));
 const shortcut=p.getByRole('link',{name:'SSO 인증 화면 열기',exact:true}).last();assert.equal(await shortcut.getAttribute('href'),origin+'/account#sso-auth');assert.equal(await shortcut.getAttribute('target'),null);
 await p.setViewportSize({width:390,height:700});await p.waitForFunction(()=>{const r=document.getElementById('rist-help-panel').getBoundingClientRect();return r.x>=0&&r.right<=innerWidth+1;});await shortcut.scrollIntoViewIfNeeded();const box=await shortcut.boundingBox();assert(box&&box.width>0&&box.x>=0&&box.x+box.width<=390,JSON.stringify(box));await p.screenshot({path:path.join(output,'links-'+version.slice(0,2)+'.png')});
 // Shell only; authentication and chat endpoints stay real. No SSO credentials or verification requests.
 await p.route('**/account',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:'<html><head><meta charset="utf-8"><script defer src="/assets/help_chat.js"></script><link rel="stylesheet" href="/assets/help_chat.css"></head><body><h1>내 계정</h1><section id="sso-auth"><h2>보고서 전송 인증</h2></section></body></html>'}));
 await shortcut.click();await p.waitForURL(origin+'/account#sso-auth');assert(await p.locator('#sso-auth').isVisible());await p.locator('#rist-help-launcher').click();await send.waitFor();assert.match(await p.locator('.rh-log').textContent(),/링크를 줘/);assert.equal(await p.getByRole('link',{name:'SSO 인증 화면 열기',exact:true}).last().getAttribute('href'),origin+'/account#sso-auth');assert.deepEqual(errors,[]);
 console.log(version+': Gemma SSO link, mobile bounds, click-to-anchor and restored shortcut passed');await c.close();
}}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
