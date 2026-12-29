const {test}=require('node:test');
const assert=require('node:assert/strict');

async function fixture(t,status) {
  const {browserSession}=await import('../edging_hub/web/browser-session.js');
  const sent=[],notices=[];
  let ended=false, attempts=0, rejectStart=false, reset=false;
  globalThis.document={hidden:false};
  globalThis.Worker=class {
    postMessage({id,type}){
      sent.push(type);
      if(!id)return;
      const value=type==='snapshot'?{events:[],rows:[]}:true;
      const error=type==='prepare' && rejectStart?'unavailable':null;
      queueMicrotask(()=>this.onmessage({data:{id,value,error}}));
    }
    terminate(){ended=true;}
  };
  t.after(()=>{delete globalThis.Worker;delete globalThis.document;});
  async function remote(path,method,body){
    if(path==='browser/start')return {game:'id',lease:120,sensor:'device',token_seconds:300};
    attempts++;
    if(status!==null)throw Object.assign(Error('unavailable'),{status});
    return {closed:true,seq:body.seq};
  }
  const ble={handoff(){},close(){reset=true;}};
  const local=browserSession(remote,null,()=>null,()=>true,ble,()=>{},()=>{},text=>notices.push(text));
  return {local,sent,notices,fail(){rejectStart=true;},ended:()=>ended,attempts:()=>attempts,reset:()=>reset};
}

test('lost reservation stops ownership and unblocks the result screen',async t=>{
  const run=await fixture(t,409);
  await run.local.start({});
  assert.equal(await run.local.finish(),false);
  assert.ok(run.ended() && run.sent.includes('retire'));
  assert.equal(run.attempts(),1);
  assert.match(run.notices[0],/могли не сохраниться/);
});

test('profile teardown destroys the worker even with a cancelled transport',async t=>{
  const run=await fixture(t,0);
  await run.local.start({});
  run.local.dispose();
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(run.ended() && run.sent.includes('retire'));
  assert.equal(run.notices.length,0);
});

test('a failed device preparation releases the Civet handover and reservation',async t=>{
  const run=await fixture(t,null);
  run.fail();
  await assert.rejects(run.local.start({}),/unavailable/);
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(run.reset() && run.ended());
  assert.equal(run.local.active,false);
});
