const {test}=require('node:test');
const assert=require('node:assert/strict');

class Context {
  state='running';
  currentTime=10;
  destination={};
  scheduled=[];
  createGain() {return {gain:{value:0},connect(){}};}
  createBuffer() {return {getChannelData:()=>new Float32Array(576)};}
  createBufferSource() {
    const source={connect(){},start(at){this.at=at;},stop(){this.stopped=true;}};
    this.scheduled.push(source);
    return source;
  }
  resume() {return Promise.resolve();}
  close() {this.state='closed'; return Promise.resolve();}
  sampleRate=48000;
}

test('browser metronome schedules only audible beats and cancels pending sound on pause',async()=>{
  const {BrowserMetronome}=await import('../edging_hub/web/browser-metronome.js');
  const context=new Context();
  const player=new BrowserMetronome(()=>context);
  player.arm();
  const ticks=[[1,5.01,true],[2,5.02,false],[3,5.04,true]];
  player.update(ticks,5,1000);
  player.update(ticks,5,1000);
  assert.deepEqual(context.scheduled.map(node=>node.at),[10.01,10.04]);
  player.update([[1,5.01,false],[2,5.02,false],[3,5.03,true]],5,1000);
  assert.equal(context.scheduled[0].stopped,true);
  assert.equal(context.scheduled[1].stopped,true);
  assert.ok(Math.abs(context.scheduled[2].at-10.03)<1e-8);
  player.silence();
  assert.equal(context.scheduled[2].stopped,true);
  player.close();
  assert.equal(context.state,'closed');
});

test('the lab records reached audio beats once, excluding cancelled and silent beats',async()=>{
  const {BrowserMetronome}=await import('../edging_hub/web/browser-metronome.js');
  const ctx=new Context(), player=new BrowserMetronome(()=>ctx);
  const clicks=[];
  player.onBeat=ms=>clicks.push(Math.round(ms));
  await player.arm();
  const ticks=[[1,5.01,true],[2,5.02,false],[3,5.04,true]];
  player.update(ticks,5,1000);
  assert.deepEqual(clicks,[]);
  ctx.currentTime+=.015;
  player.update(ticks,5.015,1015);
  player.update(ticks,5.015,1015);
  player.silence();
  ctx.currentTime+=1;
  player.update([],6,2015);
  assert.deepEqual(clicks,[1010]);
  player.close();
});

test('browser metronome recovers interrupted audio without replaying the old schedule',async()=>{
  const {BrowserMetronome}=await import('../edging_hub/web/browser-metronome.js');
  const context=new Context();
  let resumed=0;
  context.resume=async()=>{resumed++;context.state='running';};
  const player=new BrowserMetronome(()=>context);
  await player.recover(1000);
  assert.equal(player.context,undefined);
  await player.arm();
  player.update([[1,5.04,true]],5,1000);
  context.state='interrupted';
  await player.recover(2000);
  assert.equal(resumed,1);
  assert.equal(context.scheduled[0].stopped,true);
  player.update([[1,9,true],[2,10.03,true]],10,2000);
  assert.equal(context.scheduled.length,2);
  assert.ok(Math.abs(context.scheduled[1].at-10.03)<1e-8);
  player.close();
});

test('the first click subtracts the age of a delayed WebSocket frame',async()=>{
  const {BrowserMetronome, ServerClock}=await import('../edging_hub/web/browser-metronome.js');
  const clock=new ServerClock();
  clock.observe(2000,82.1,2200);
  clock.observe(2250,82.5,2650);
  assert.equal(clock.noticeDelay(2650),200);
  const first=82.7;
  const delay=.5;
  const age=clock.frameAge(82.2,2650);
  assert.ok(Math.abs(age-.45)<1e-8);
  const context=new Context();
  const player=new BrowserMetronome(()=>context);
  player.arm();
  player.update([[0,first,true]],first,2650,delay-age);
  assert.equal(context.scheduled.length,1);
  assert.ok(Math.abs(context.scheduled[0].at-10.05)<1e-8);
});

test('the Handy notice reserve uses the newest probe and rejects stale or out-of-budget data',async()=>{
  const {ServerClock}=await import('../edging_hub/web/browser-metronome.js');
  const clock=new ServerClock();
  clock.observe(1000,70,1020);
  clock.observe(4000,73.03,4640);
  clock.observe(3900,73.29,4780);
  assert.ok(Math.abs(clock.noticeDelay(4780)-600)<1e-8);
  assert.ok(Math.abs(clock.offset-68.99)<1e-8);
  assert.equal(clock.noticeDelay(11000),null);
  clock.observe(12000,81.49,12980);
  assert.ok(Math.abs(clock.noticeDelay(12980)-490)<1e-8);
  clock.observe(15000,84.55,16100);
  assert.equal(clock.noticeDelay(16100),null);
  assert.ok(Math.abs(clock.offset-68.99)<1e-8);
});

test('a sub-millisecond clock reply stays valid with an integer send timestamp',async()=>{
  const {ServerClock}=await import('../edging_hub/web/browser-metronome.js');
  const clock=new ServerClock();
  const sent=100.65;
  const received=100.9;
  clock.observe(Math.floor(sent),70,received);
  assert.ok(Math.abs(clock.noticeDelay(received)-.45)<1e-8);
});

test('game motion follows hit slots and acknowledged points without extrapolating',async()=>{
  const {manualPosition, plannedPosition}=await import('../edging_hub/web/game-motion.js');
  const ticks=[[0,10,true],[1,12,false],[2,13,true],[3,13.5,true]];
  assert.equal(manualPosition(ticks,10),0);
  assert.equal(manualPosition(ticks,11),100);
  assert.equal(manualPosition(ticks,12.5),0);
  assert.equal(manualPosition(ticks,13.25),100);
  assert.equal(manualPosition(ticks,13.5),0);
  assert.equal(manualPosition(ticks,13.25,13),null);
  const motion={until:13.2,points:[[12,20],[12.5,31],[13,20],[13.5,26]]};
  assert.equal(plannedPosition(motion,12.25),25.5);
  assert.equal(plannedPosition(motion,12.5),31);
  assert.equal(plannedPosition(motion,11.9),null);
  assert.equal(plannedPosition(motion,13.2),null);
});
