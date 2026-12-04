// Optional live-model regression. Use only an isolated loopback preview server.
// Expected source checks do not replace reading the returned answers for accuracy.
const assert=require('node:assert/strict'),http=require('node:http'),fs=require('node:fs');
const cases=require('./help_chat_conversations.json');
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
  for(const turn of sample.turns){const start=Date.now(),reply=await ask({question:turn.question,context:sample.context,history:history.slice(-6)});
   const passed=reply.mode==='llm'&&(!turn.expectedSource||reply.sources.some(s=>s.id===turn.expectedSource));
   results.push({context:sample.context,question:turn.question,seconds:(Date.now()-start)/1000,passed,reply});
   console.log(JSON.stringify(results[results.length-1]));
   history.push({role:'user',content:turn.question},{role:'assistant',content:reply.answer.slice(0,1500)});
  }
 }
 if(process.env.RIST_HELP_RESULTS)fs.writeFileSync(process.env.RIST_HELP_RESULTS,JSON.stringify(results,null,2));
 assert(results.every(r=>r.passed),'Review failures in actual model answers');console.log(results.length+' live turns passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
