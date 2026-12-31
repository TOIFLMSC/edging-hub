const {test}=require('node:test');
const assert=require('node:assert/strict');
const {lostSeriesControl,runSeries}=require('../edging_hub/web/lab-series.js');

const plan={items:['smoke','pause','smoke']};
const complete={outcome:'complete',stop_confirmed:true};

test('a paused scenario must retain drive control until a confirmed finish',()=>{
  const frame={state:{phase:'paused'},control:true,handy_armed:true};
  assert.equal(lostSeriesControl(frame,true),false);
  frame.handy_armed=false;
  assert.equal(lostSeriesControl(frame,true),true);
  assert.equal(lostSeriesControl(frame,false),false);
  frame.state.phase='finished';
  assert.equal(lostSeriesControl(frame,true),false);
});

test('a repeated scenario follows the previous closure and fresh stand check',async()=>{
  const events=[];
  const reports=await runSeries(plan,async (scenario,index)=>{
    events.push('start '+index);
    return {report:{...complete,scenario},closed:new Promise(resolve=>setImmediate(()=>{
      events.push('close '+index);
      resolve();
    }))};
  },async next=>{
    events.push('check '+next);
    return true;
  },new AbortController().signal);
  assert.deepEqual(reports.map(report=>report.scenario),plan.items);
  assert.deepEqual(events,['start 0','close 0','check pause','start 1','close 1','check smoke','start 2','close 2']);
});

test('a last-step BLE teardown failure is visible even if it aborts the series',async()=>{
  const controller=new AbortController();
  const failures=[];
  const closed=Promise.withResolvers();
  const done=runSeries({items:['tempo']},()=>({report:complete,closed:closed.promise}),
    ()=>assert.fail('unexpected grant'),controller.signal,(_,reason)=>failures.push(reason));
  await new Promise(resolve=>setImmediate(resolve));
  controller.abort();
  closed.resolve(false);
  await done;
  assert.deepEqual(failures,['closure']);
});

test('a failed run, missing stop confirmation or rejected closure never advances',async()=>{
  for(const outcome of ['stopped','interrupted','incomplete','rejected','complete']){
    const report={outcome,stop_confirmed:outcome!=='complete'};
    const reports=await runSeries(plan,()=>({report}),()=>true,new AbortController().signal);
    assert.deepEqual(reports,[report]);
  }
  for(const closed of [false,Promise.reject(Error('socket lost'))]){
    const reports=await runSeries(plan,()=>({report:complete,closed}),()=>true,new AbortController().signal);
    assert.deepEqual(reports,[complete]);
  }
});

test('a busy or unavailable stand stops the series before the next grant',async()=>{
  for(const check of [()=>false,()=>{throw Error('unavailable');}]){
    const reports=await runSeries(plan,()=>({report:complete}),check,new AbortController().signal);
    assert.deepEqual(reports,[complete]);
  }
});

test('a failed transition reports its own stage, without advancing',async()=>{
  for(const closed of [true,false]){
    const failures=[];
    const reports=await runSeries(plan,()=>({report:complete,closed}),()=>false,
      new AbortController().signal,(report,reason)=>failures.push([report,reason]));
    assert.deepEqual(reports,[complete]);
    assert.deepEqual(failures,[[complete,closed?'availability':'closure']]);
  }
});

test('the same deadline covers both the previous closure and the next check',async t=>{
  t.mock.timers.enable({apis:['setTimeout']});
  const wait=new Promise(()=>{});
  for(const closed of [wait,undefined]){
    const result=runSeries(plan,()=>({report:complete,closed}),()=>wait,new AbortController().signal);
    await new Promise(resolve=>setImmediate(resolve));
    t.mock.timers.tick(10000);
    assert.deepEqual(await result,[complete]);
  }
});

test('a hidden or disposed tab cancels a pending check and ignores late success',async()=>{
  const controller=new AbortController();
  const check=async (_,signal)=>{
    controller.abort();
    assert.equal(signal.aborted,true);
    return true;
  };
  const reports=await runSeries(plan,()=>({report:complete}),check,controller.signal);
  assert.deepEqual(reports,[complete]);
});
