// Run against an isolated preview server; never a production origin.
// Mac Chrome with native / Chrome49-UA policies is not Windows Supermium certification.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('playwright');
const origin=process.env.RIST_HELP_ORIGIN,output=process.env.RIST_HELP_ARTIFACTS;
assert(origin&&/^http:\/\/127\.0\.0\.1:\d+$/.test(origin),'isolated loopback RIST_HELP_ORIGIN required');fs.mkdirSync(output,{recursive:true});
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
 try{for(const legacy of [false,true])for(const [url,kind] of [['/','GENERAL'],['/ftir','FTIR'],['/raman','RAMAN'],['/tem','TEM'],['/api/v1/xrd/workbench/','XRD']]){
  const context=await browser.newContext({viewport:{width:1280,height:900},userAgent:'Mozilla/5.0 (Windows NT 5.1) AppleWebKit/537.36 Chrome/'+(legacy?'49.0.2623.75':'144.0.0.0 Supermium/144.0')+' Safari/537.36',hasTouch:true});
  const page=await context.newPage();page.setDefaultTimeout(15000);const errors=[],requests=[];page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>d.dismiss());
  let mode='llm',held;
  await page.route('**/api/v1/help/chat',async route=>{
   const value=route.request().postDataJSON();requests.push(value);assert.deepEqual(Object.keys(value).sort(),['context','history','question','screen','sessionScope']);assert.equal(value.context,kind);
   if(mode==='wait'){held=route;return;}
   if(mode==='clarify')return route.fulfill({contentType:'application/json',body:JSON.stringify({answer:'어떤 작업을 하려는 건가요?',mode:'llm',kind:'clarify',sources:[],reason:''})});
   if(mode==='error')return route.fulfill({status:401,contentType:'application/json',body:'{}'});
   return route.fulfill({contentType:'application/json',body:JSON.stringify({answer:'피크 삭제 모드에서 라벨을 클릭하고 Esc로 종료하세요. <img src=x>',mode:mode,sources:[{id:'peak-delete',title:'피크 삭제',text:'점 또는 라벨을 클릭합니다. <script>test</script>'}],reason:mode==='manual'?'unavailable':''})});
  });
  const launcher=page.locator('#rist-help-launcher'),panel=page.locator('#rist-help-panel'),input=page.getByLabel('사용법 질문',{exact:true});
  async function bounds(){await page.waitForFunction(()=>{var p=document.getElementById('rist-help-panel'),r=p&&p.getBoundingClientRect();return r&&r.x>=0&&r.y>=0&&r.right<=innerWidth+1&&r.bottom<=innerHeight+1;});const b=await panel.boundingBox(),v=page.viewportSize();assert(b&&b.x>=0&&b.y>=0&&b.x+b.width<=v.width+1&&b.y+b.height<=v.height+1,JSON.stringify({b,v}));assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));}
  async function ask(text){await input.fill(text);await page.getByRole('button',{name:'질문 보내기',exact:true}).click();await page.locator('.rh-status').filter({hasText:mode==='manual'?'기본 도움말 안내':'답변 완료'}).waitFor();}
  try{
   await page.goto(origin+url);await launcher.waitFor();assert.equal(await launcher.count(),1);await launcher.click();await input.waitFor();await page.getByRole('button',{name:'질문 보내기',exact:true}).waitFor();await bounds();
   const a=await panel.boundingBox(),header=page.locator('.rh-head');await page.mouse.move(a.x+90,a.y+20);await page.mouse.down();await page.mouse.move(a.x-120,a.y-80,{steps:8});await page.mouse.up();const b=await panel.boundingBox();assert(b.x<a.x-100&&b.y<a.y-50);await bounds();
   await header.focus();await page.keyboard.press('ArrowLeft');const c=await panel.boundingBox();assert(Math.abs(c.x-b.x+20)<2);await page.keyboard.press('Home');await bounds();
   await input.fill('피크 삭제');await input.dispatchEvent('compositionstart');await input.press('Enter');assert.equal(requests.length,0);await input.dispatchEvent('compositionend');await input.press('Shift+Enter');assert.equal(requests.length,0);
   await ask('피크 삭제 방법');assert.equal(requests[0].history.length,0);assert.equal(await panel.locator('img,script').count(),0);await panel.locator('summary').click();assert.match(await panel.textContent(),/<script>/);
   await page.getByRole('button',{name:'도움말 닫기',exact:true}).click();assert(await panel.isHidden());await launcher.click();assert.match(await panel.textContent(),/피크 삭제 모드/);await page.getByRole('button',{name:'질문 보내기',exact:true}).waitFor();
   mode='manual';await ask('그건 어디에 있나요?');assert.equal(requests[1].history.length,2);
   mode='clarify';await input.fill('잘 모르겠어');await page.getByRole('button',{name:'질문 보내기',exact:true}).click();await page.locator('.rh-status').filter({hasText:'이어서 안내'}).waitFor();
   mode='llm';await ask('그래프를 한 개씩 옮기고 싶어');assert.equal(requests[3].history.length,6);assert.equal(requests[3].history[5].content,'어떤 작업을 하려는 건가요?');
   mode='error';await input.fill('다시 조회');await page.getByRole('button',{name:'질문 보내기',exact:true}).click();await page.locator('.rh-status').filter({hasText:'로그인 상태'}).waitFor();assert.equal(await input.inputValue(),'다시 조회');
   mode='wait';await page.getByRole('button',{name:'질문 보내기',exact:true}).click();await page.getByRole('button',{name:'답변 요청 취소',exact:true}).waitFor();await page.getByRole('button',{name:'답변 요청 취소',exact:true}).click();await page.locator('.rh-status').filter({hasText:'질문을 취소'}).waitFor();if(held)await held.abort().catch(()=>{});
   await page.getByRole('button',{name:'새 대화',exact:true}).click();mode='llm';await ask('처음부터');assert.equal(requests[requests.length-1].history.length,0);
   for(const size of [{width:900,height:700},{width:390,height:700},{width:320,height:600},{width:1280,height:900}]){await page.setViewportSize(size);await bounds();}
   if(kind==='FTIR'){
    await page.evaluate(()=>{const f=document.createElement('iframe');f.src='/raman';f.id='help-nested';document.body.appendChild(f);});await page.frameLocator('#help-nested').locator('body').waitFor();
    await page.waitForFunction(()=>document.querySelector('#help-nested').contentDocument.readyState==='complete');assert.equal(await page.frameLocator('#help-nested').locator('#rist-help-launcher').count(),0);
    await page.locator('#help-nested').evaluate(e=>e.remove());
   }
   await page.screenshot({path:path.join(output,kind+(legacy?'-legacy':'-native')+'.png')});
   await input.press('Escape');assert(await panel.isHidden());assert.deepEqual(errors,[]);console.log(kind+(legacy?'-legacy':'-native')+': move, keyboard, IME, source text, history, cancel, auth failure, responsive bounds passed');
  }catch(e){await page.screenshot({path:path.join(output,kind+'-failure.png'),fullPage:true});throw e;}finally{await context.close();}
 }}finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
