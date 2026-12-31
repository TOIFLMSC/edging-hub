const {test}=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {runInNewContext}=require('node:vm');

test('a finished snapshot delivers the last frame before an immediate close acknowledgement',async ()=>{
  let phase='play',tick;
  const messages=[];
  const self={postMessage:data=>messages.push(data)};
  const engine={
    start(){},
    guard(){},
    poll:render=>render?JSON.stringify({state:{phase},control:true}):null,
    message:async raw=>{
      const {type,body}=JSON.parse(raw);
      if(type==='command' && body.action==='stop_session')phase='finished';
      return JSON.stringify(type==='snapshot'?{state:{phase},rows:[],events:[]}:true);
    }
  };
  runInNewContext(readFileSync(require.resolve('../edging_hub/web/session-worker.js'),'utf8'),{
    self,URL,location:{href:'https://example.invalid/session-worker.js'},
    performance:{timeOrigin:1000,now:()=>100},
    setInterval:callback=>{tick=callback;},
    importScripts(){},fetch:async()=>({ok:true,arrayBuffer:async()=>new ArrayBuffer(0)}),
    loadPyodide:async()=>({loadPackage(){},unpackArchive(){},pyimport:()=>engine})
  });
  const send=(type,data={})=>self.onmessage({data:{type,...data}});
  await send('boot');
  await send('reserve',{spec:{},until:2000,wall:Date.now()+10000,tokenEnd:2000});
  await send('pulse',{at:1100,visible:true,sound:true});
  await send('command',{body:{action:'play'}});
  tick();
  await send('snapshot',{id:1});
  await send('command',{body:{action:'stop_session'}});
  await send('snapshot',{id:2});
  await send('snapshot',{id:3});
  assert.deepEqual(messages.map(m=>m.frame?.state.phase??m.id),['play',1,'finished',2,3]);
  assert.equal(messages[2].frame.control,true);
  assert.equal(messages[3].value.state.phase,'finished');
});

test('a failed early warmup completes a pending series without needing a click',async t=>{
  const {browserSession}=await import('../edging_hub/web/browser-session.js');
  const calls=[];
  globalThis.Worker=class {
    postMessage({id}){queueMicrotask(()=>this.onmessage({data:{id,error:'sensitive text'}}));}
    terminate(){}
  };
  t.after(()=>{delete globalThis.Worker;});
  const diagnostic={onLoss(){},cancel(){calls.push('cancel');},fail(code){calls.push(code);}};
  const local=browserSession(null,{diagnostic});
  await assert.rejects(local.warm());
  assert.equal(calls[0],'engine_boot');
  assert.equal(calls.filter(c=>c==='engine_boot').length,1);
});

async function fixture(t,status,options={}) {
  const {browserSession}=await import('../edging_hub/web/browser-session.js');
  const sent=[],notices=[];
  let ended=false, attempts=0, rejectStart=false, reset=false;
  globalThis.document={hidden:false};
  globalThis.Worker=class {
    postMessage({id,type}){
      sent.push(type);
      if(!id)return;
      const value=type==='snapshot'?options.snapshot?.()??{events:[],rows:[]}:true;
      const error=type==='prepare' && rejectStart?'unavailable':null;
      queueMicrotask(()=>this.onmessage({data:{id,value,error}}));
    }
    terminate(){ended=true;}
  };
  t.after(()=>{delete globalThis.Worker;delete globalThis.document;});
  async function remote(path,method,body){
    if(path==='civet/calibration/profiles')return {profiles:[]};
    if(path==='civet/calibration/sessions')return {sessions:[]};
    if(path==='browser/start')return {game:'id',lease:120,sensor:'device',token_seconds:300};
    attempts++;
    if(options.sync)return options.sync(body);
    if(status!==null)throw Object.assign(Error('unavailable'),{status});
    return {closed:true,seq:body.seq};
  }
  const ble={handoff(){},close(){reset=true;}};
  const local=browserSession(remote,null,()=>null,()=>true,ble,()=>{},()=>{},text=>notices.push(text));
  return {local,sent,notices,fail(){rejectStart=true;},ended:()=>ended,attempts:()=>attempts,reset:()=>reset};
}

test('calibration lists are not replaced by a local sensor status',async t=>{
  const run=await fixture(t,null);
  await run.local.start({});
  assert.deepEqual(await run.local.api('civet/calibration/profiles'),{profiles:[]});
  assert.deepEqual(await run.local.api('civet/calibration/sessions'),{sessions:[]});
  assert.equal(run.sent.includes('sensor'),false);
  await run.local.api('civet');
  assert.ok(run.sent.includes('sensor'));
  await run.local.finish();
});

test('lost reservation stops ownership and unblocks the result screen',async t=>{
  const run=await fixture(t,409);
  await run.local.start({});
  assert.equal(await run.local.finish(),false);
  assert.ok(run.ended() && run.sent.includes('retire'));
  assert.equal(run.attempts(),1);
  assert.match(run.notices[0],/могли не сохраниться/);
});

test('explicit access revocation does not wait for journal transport',async t=>{
  const run=await fixture(t,null,{sync:()=>new Promise(()=>{})});
  await run.local.start({});
  const result=run.local.finish();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(run.attempts(),1);
  await run.local.revoked();
  assert.equal(await result,false);
  assert.ok(run.ended() && run.sent.includes('retire'));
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

test('exit during replay cannot turn stale quiet chunks into an acknowledgement of Stop',async t=>{
  const received=[];
  let paused=true;
  const run=await fixture(t,null,{
    snapshot:()=>({events:[],rows:paused?Array(105).fill({}):[],quiet:paused}),
    sync:body=>{
      received.push(body);
      if(body.seq===1){
        paused=false;
        run.local.dispose();
      }
      return {seq:body.seq,closed:body.abandon,lease:120};
    }
  });
  await run.local.start({});
  await run.local.finish();
  assert.deepEqual(received.map(p=>[p.quiet,p.abandon]),[[true,false],[true,false],[false,true]]);
});
