// Mac Chromium + real server/PPT/PDF, not Windows hardware certification.
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawn,execFileSync}=require('node:child_process'),{chromium}=require('playwright');
const output=fs.mkdtempSync(path.join(os.tmpdir(),'rist-tem-spectrum-browser-'));
const server=spawn(process.env.RIST_TEST_PYTHON||'python3',['-u',path.join(__dirname,'tem_spectrum_fixture.py'),output],{env:process.env});
let logs='';server.stderr.on('data',data=>logs+=data);
const startup=new Promise((resolve,reject)=>{let data='';server.stdout.on('data',chunk=>{data+=chunk;if(data.includes('\n'))resolve(JSON.parse(data.split('\n')[0]));});server.on('exit',code=>reject(Error('fixture exited '+code+' '+logs)));});
(async()=>{let browser;try{
 const info=await startup,origin='http://127.0.0.1:'+info.port;fs.writeFileSync(path.join(output,'fixture.json'),JSON.stringify(info));
 browser=await chromium.launch({headless:true,executablePath:'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
 const page=await browser.newPage({viewport:{width:1500,height:1100},userAgent:process.env.RIST_TEST_UA||undefined});page.setDefaultTimeout(180000);
 const errors=[];page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>d.accept());
 const base=()=>page.evaluate(()=>location.pathname.replace(/\/edit$/,''));
 const get=async tail=>{const r=await page.request.get(origin+await base()+tail);assert.equal(r.status(),200);return r.json();};
 const ready=()=>page.waitForFunction(()=>!document.getElementById('page-add').disabled&&document.getElementById('slide-image').naturalWidth>0);
 const save=async old=>{await page.waitForFunction(old=>location.pathname.replace(/\/edit$/,'')!==old&&document.getElementById('status').textContent.includes('자동 저장 완료'),old);await ready();};
 await page.goto(origin+'/api/v1/tem/report/jobs/'+info.jobId+'/edit');await ready();
 let layout=await get('/edit-layout');const catalog=layout.spectrumPages,total=layout.pages.length;assert(catalog.length>=8);
 const panel=page.locator('#tem-spectrum-pages');const open=async()=>{if(!await panel.evaluate(e=>e.open))await panel.locator('summary').click();};await open();
 await page.locator('#edit-page').selectOption('2');await ready();await page.locator('#slide-stage').screenshot({path:path.join(output,'composition.png')});await panel.screenshot({path:path.join(output,'selection.png')});
 let old=await base();await panel.getByRole('button',{name:'전체 제외',exact:true}).click();await save(old);
 layout=await get('/edit-layout');assert.equal(layout.pages.length,total-catalog.length);assert.deepEqual(layout.spectrumPages,catalog);
 await page.reload();await ready();await open();assert.equal(await panel.locator('input:checked').count(),0);
 old=await base();await panel.locator('input').nth(2).check();await save(old);
 layout=await get('/edit-layout');assert.equal(layout.pages.length,total-catalog.length+1);assert(layout.pages.some(p=>p.id===catalog[2].id));
 const download=await page.request.get(origin+await base()+'/download');assert.equal(download.status(),200);fs.writeFileSync(path.join(output,'selected.zip'),await download.body());
 execFileSync(process.env.RIST_TEST_PYTHON||'python3',['-c',`import sys
from zipfile import ZipFile
from io import BytesIO
from pptx import Presentation
from pypdf import PdfReader
with ZipFile(sys.argv[1]) as z:
 p=next(n for n in z.namelist() if n.endswith('tem-report.pptx'))
 f=next(n for n in z.namelist() if n.endswith('tem-report.pdf'))
 doc=PdfReader(BytesIO(z.read(f)))
 assert len(Presentation(BytesIO(z.read(p))).slides)==len(doc.pages)==int(sys.argv[2])
 text=' '.join(page.extract_text() for page in doc.pages)
 assert 'Project Path' not in text and 'Project 1/Specimen' not in text and '100.00' in text
`,path.join(output,'selected.zip'),String(total-catalog.length+1)]);

 await open();old=await base();await panel.getByRole('button',{name:'전체 포함',exact:true}).click();await save(old);assert.equal((await get('/edit-layout')).pages.length,total);
 await page.setViewportSize({width:390,height:844});await page.waitForFunction(()=>innerWidth===390);await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));await open();
 const bounds=await panel.evaluate(el=>({right:el.getBoundingClientRect().right,width:innerWidth}));assert(bounds.right<=bounds.width+1,JSON.stringify(bounds));
 assert.deepEqual(errors,[]);console.log(JSON.stringify({output,total,spectra:catalog.length,selected:total-catalog.length+1,errors}));
 }finally{if(browser)await browser.close();server.kill('SIGTERM');}})().catch(e=>{console.error(e,logs);process.exitCode=1;});
