const assert=require('node:assert/strict');
(async()=>{
 const tabs=await (await fetch('http://127.0.0.1:9337/json/list')).json();
 const ws=new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl);
 await new Promise(r=>ws.addEventListener('open',r,{once:true}));
 let seq=0;const pending=new Map(),errors=[];
 ws.addEventListener('message',e=>{const m=JSON.parse(e.data);if(m.id){const p=pending.get(m.id);pending.delete(m.id);m.error?p.reject(m.error):p.resolve(m.result);}else if(m.method==='Runtime.exceptionThrown')errors.push(m.params.exceptionDetails.text+': '+m.params.exceptionDetails.exception?.description);});
 const call=(method,params={})=>new Promise((resolve,reject)=>{const id=++seq;pending.set(id,{resolve,reject});ws.send(JSON.stringify({id,method,params}));});
 const evaluate=async expression=>{const r=await call('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});if(r.exceptionDetails)throw Error(r.exceptionDetails.exception?.description);return r.result.value;};
 await call('Runtime.enable');await call('Page.enable');
 await call('Page.navigate',{url:(process.env.MERGED_REVIEW_URL||'http://127.0.0.1:8038')+'/workflow/admin'});
 for(let i=0;i<100;i++){if(await evaluate("typeof connected!=='undefined'&&connected"))break;await new Promise(r=>setTimeout(r,100));}
 assert.equal(await evaluate('connected'),true);
 const check=async(page,section,selector)=>{
   await evaluate(`navigate(${JSON.stringify(page)},true,false,${JSON.stringify(section)})`);
   assert.equal(await evaluate(`!!document.querySelector(${JSON.stringify(selector)})?.checkVisibility()`),true,selector);
 };
 await check('review','admission','#admission-form');
 assert.equal(await evaluate('navigation.currentPage'),'tasks');
 assert.equal(await evaluate("document.querySelectorAll('#admission-form').length"),1);
 await check('feedback','fulfillment','#outcome');
 assert.equal(await evaluate('navigation.currentPage'),'services');
 await check('feedback','verification','#feedback-review-form');
 await check('feedback','publish','#publication-queue');
 await check('services','completion','#completion-add-fulfillment');
 await evaluate("document.getElementById('completion-add-fulfillment').click()");
 assert.equal(await evaluate("document.getElementById('completion-fulfillment-fields').disabled"),false);
 await check('feedback','feedback','#answer');
 assert.equal(await evaluate("document.querySelectorAll('#feedback-service').length"),1);
 assert.deepEqual(errors,[]);
 console.log('PASS: legacy links, merged forms, publication panel, optional rating and runtime errors');
 ws.close();
})().catch(e=>{console.error(e);process.exitCode=1;process.exit(1);});

