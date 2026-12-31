// Never allow this test harness to send a request to a real device.
module.exports=async function mockHandyCloud(page,{interrupt=false}={}){
  const cloud={playing:false,points:0,tail:0,stream:null,paths:[]};
  await page.route('https://www.handyfeeling.com/**',async route=>{
    const req=route.request(),path=req.url().split('/v3')[1],body=req.postDataJSON();
    cloud.paths.push(path);
    if(cloud.down)return route.abort();
    if(interrupt && cloud.playing && path==='/settings/slider' && !cloud.profileFailure){
      cloud.profileFailure=true;
      return route.abort();
    }
    if(req.headers().authorization!=='Bearer fixture-token'||req.headers()['x-connection-key']!=='fixture-device')
      return route.fulfill({status:401});
    const replies={
      '/info':{fw_version:'4.3.0',hw_model_name:'H02_pro'},
      '/mode':{mode:4},'/connected':{connected:true},
      '/slider/state':{position:.2},'/slider/stroke':{min:0,max:1,min_absolute:5,max_absolute:119.326},
      '/settings/slider':{x_max_speed:450,x_limit_start:0,x_limit_stop:124.326,overclock_enabled:false},
      '/hstp/clocksync?s=true':{time:Date.now(),clock_offset:0,rtd:10}
    };
    if(path==='/hsp/setup')cloud.stream=body.stream_id;
    if(path==='/hsp/play')cloud.playing=true;
    if(path==='/hsp/stop')cloud.playing=false;
    if(path==='/hsp/flush')cloud.points=cloud.tail=0;
    const add=body?.add??body;
    if(add?.points){
      cloud.points=(add.flush?0:cloud.points)+add.points.length;
      cloud.tail=add.tail_point_stream_index;
    }
    const result=replies[path]??{stream_id:cloud.stream,play_state:cloud.playing?1:2,
      tail_point_stream_index:cloud.tail,points:cloud.points};
    await route.fulfill({json:path==='/servertime'?{server_time:Date.now()}:{result},
      headers:{'access-control-allow-origin':'*'}});
  });
  return cloud;
};
