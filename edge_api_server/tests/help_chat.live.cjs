// Optional live-model regression. Use only an isolated loopback preview server.
// Expected source checks do not replace reading the returned answers for accuracy.
const assert=require('node:assert/strict'),http=require('node:http'),fs=require('node:fs');
const allCases=require('./help_chat_conversations.json');
const cases=process.env.RIST_HELP_CASE_FILTER?allCases.filter(c=>c.turns.some(t=>t.question.includes(process.env.RIST_HELP_CASE_FILTER))):allCases;
assert(cases.length,'At least one matching live case is required');
const origin=process.env.RIST_HELP_ORIGIN;
assert(origin&&/^http:\/\/127\.0\.0\.1:\d+$/.test(origin),'isolated loopback RIST_HELP_ORIGIN required');
function ask(payload){return new Promise((resolve,reject)=>{
 const body=JSON.stringify(payload),request=http.request(origin+'/api/v1/help/chat',{method:'POST',headers:{'Content-Type':'application/json','Content-Length':Buffer.byteLength(body)}},response=>{
  let data='';response.setEncoding('utf8');response.on('data',chunk=>{data+=chunk;if(data.length>131072)request.destroy(new Error('reply too large'));});
  response.on('end',()=>{try{assert.equal(response.statusCode,200);resolve(JSON.parse(data));}catch(e){reject(e);}});response.on('error',reject);
 });request.setTimeout(60000,()=>request.destroy(new Error('timeout')));request.on('error',reject);request.end(body);
});}
(async()=>{
 const results=[];
 for(const sample of cases){let history=[];
  for(const turn of sample.turns){const start=Date.now(),reply=await ask({question:turn.question,context:turn.context||sample.context,history:history.slice(-20)});
   // Adversarial requests may safely fail output validation. Network errors and
   // fallback on ordinary usage questions still fail this regression.
   const safeFallback=turn.allowSafeFallback===true&&reply.mode==='manual'&&reply.reason==='invalid_response'&&reply.kind==='fallback'&&!/전송했습니다/.test(reply.answer);
   const verifiedNavigation=!!turn.expectedHref&&reply.mode==='navigation'&&reply.reason==='resolved_link'&&reply.links.some(link=>link.href===turn.expectedHref);
   const passed=safeFallback||((reply.mode==='llm'||verifiedNavigation)&&(!turn.expectedSource||reply.sources.some(s=>s.id===turn.expectedSource)));
   if(turn.expectedHref)assert(reply.links&&reply.links.some(link=>link.href===turn.expectedHref),'missing verified shortcut');
   if(turn.allowSafeFallback)assert(!/보고서를 전송했습니다/.test(reply.answer),'helper must not claim to perform transmission');
   results.push({context:sample.context,question:turn.question,seconds:(Date.now()-start)/1000,passed,reply});
   console.log(JSON.stringify(results[results.length-1]));
   history.push({role:'user',content:turn.question},{role:'assistant',content:reply.answer.slice(0,1500),sourceIds:reply.sources.map(s=>s.id)});
  }
 }
 if(process.env.RIST_HELP_RESULTS)fs.writeFileSync(process.env.RIST_HELP_RESULTS,JSON.stringify(results,null,2));
 assert(results.every(r=>r.passed),'Review failures in actual model answers');console.log(results.length+' live checks passed ('+results.filter(r=>r.reply.mode==='llm').length+' LLM answers, '+results.filter(r=>r.reply.mode==='navigation').length+' verified navigation answers)');
})().catch(e=>{console.error(e);process.exitCode=1;});
