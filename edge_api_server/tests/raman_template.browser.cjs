// Real RAW -> new default PPT -> direct revision -> download, isolated from LIMS.
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawn}=require('node:child_process'),{chromium}=require('playwright');
const output=fs.mkdtempSync(path.join(os.tmpdir(),'rist-raman-template-browser-'));
const server=spawn(process.env.RIST_TEST_PYTHON||'python3',['-u',path.join(__dirname,'spectrum_workflow_fixture.py'),output],{env:process.env});
let logs='';server.stderr.on('data',d=>logs+=d);
const port=new Promise((resolve,reject)=>{let text='';server.stdout.on('data',d=>{text+=d;if(text.includes('\n'))resolve(JSON.parse(text.split('\n')[0]).port);});server.on('exit',code=>reject(Error('fixture '+code+' '+logs)));});
(async()=>{let browser;try{
 const origin='http://127.0.0.1:'+await port;
 browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH||'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
 for(const legacy of [false,true]){
  const context=await browser.newContext({viewport:{width:legacy?390:1440,height:1000},...(legacy?{userAgent:'Mozilla/5.0 (Windows NT 5.1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/49.0.2623.75 Safari/537.36'}:{})});
  const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>d.accept());page.setDefaultTimeout(60000);
  const raw=Buffer.from(Array.from({length:201},(_,i)=>{const x=1000+i*5;return x+'\t'+(.1+Math.exp(-((x-1350)**2)/800)+1.2*Math.exp(-((x-1580)**2)/1200));}).join('\n'));
  const builtin={id:'builtin-raman-20261209',name:'Raman 기본 양식 · 의뢰정보와 스펙트럼',experiment:'RAMAN',builtin:true,default:true,readOnly:true};
  // Auth/scoping of this registry is covered by FastAPI tests; this fixture has no accounts.
  await page.route('**/api/v1/report-ppt/templates**',route=>route.fulfill({json:route.request().url().endsWith('/templates')?{revision:0,items:[builtin]}:{...builtin,revision:0,content:{version:3,name:builtin.name,experiment:'RAMAN',nativeTemplate:'raman-a4-20261209'}}}));
  await page.goto(origin+'/raman');await page.waitForFunction(()=>document.getElementById('sw-step-2')&&!document.getElementById('sw-step-2').disabled);
  await page.locator('#raman-file-input').setInputFiles({name:'raman-test.txt',mimeType:'text/plain',buffer:raw});
  await page.locator('#sw-step-2').click();await page.locator('#sw-graph-name').fill('검증용 Raman');await page.locator('#sw-save-graph').click();
  await page.waitForFunction(()=>document.querySelectorAll('.sw-card').length===1&&!document.getElementById('sw-save-graph').disabled);
  await page.locator('#sw-next').click();console.log('Generating Raman',{legacy});
  const frame=page.frameLocator('#sw-report-editor');await frame.locator('#edit-page').waitFor();
  const ready=()=>page.waitForFunction(()=>{const f=document.getElementById('sw-report-editor'),d=f&&f.contentDocument;return d&&d.getElementById('slide-image').naturalWidth>0&&!d.getElementById('page-add').disabled;});
  await ready();console.log('Preview ready',{legacy});
  const base=()=>page.locator('#sw-report-editor').evaluate(f=>f.contentWindow.location.pathname.replace(/\/edit$/,''));const old=await base();
  const layout=await (await page.request.get(origin+old+'/edit-layout')).json();assert(Math.abs(layout.ratio-9906000/6858000)<1e-9);assert(layout.pages.length>=3);
  const data=await (await page.request.get(origin+old+'/editor-data')).json();assert.equal(data.document.nativeTemplate,'raman-a4-20261209');
  await frame.locator('.ppt-template-manager summary').click();await frame.getByText('기본 제공 · A4 가로',{exact:false}).waitFor();
  assert.equal(await frame.getByLabel('PPT 템플릿 선택',{exact:true}).inputValue(),builtin.id);
  await frame.locator('#edit-page').selectOption('0');
  await frame.getByRole('button',{name:'PPT 편집 · 보고서 제목',exact:true}).click();
  await frame.getByLabel('PPT 수정 · 보고서 제목',{exact:true}).fill('Raman 기본 양식 검증 완료');
  await page.waitForFunction(old=>document.getElementById('sw-report-editor').contentWindow.location.pathname.replace(/\/edit$/,'')!==old,old);await ready();
  const current=await base(),revised=await (await page.request.get(origin+current+'/editor-data')).json();assert.equal(revised.document.title,'Raman 기본 양식 검증 완료');
  await frame.locator('#edit-page').selectOption('2');await frame.locator('#slide-image').waitFor();
  await page.screenshot({path:path.join(output,legacy?'legacy.png':'desktop.png')});
  const res=await page.request.get(origin+current+'/download');assert.equal(res.status(),200);fs.writeFileSync(path.join(output,legacy?'legacy.zip':'desktop.zip'),await res.body());
  assert.deepEqual(errors,[]);console.log(JSON.stringify({legacy,pages:layout.pages.length,ratio:layout.ratio,errors}));await context.close();
 }
 console.log(output);
}finally{if(browser)await browser.close();server.kill('SIGTERM');}})().catch(e=>{console.error(e);console.error(logs);process.exitCode=1;});
