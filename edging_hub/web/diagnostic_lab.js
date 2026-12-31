import {openGame} from './game.js';
import {el} from './editor.js';
import {civetDevice} from './civet-device.js';
import {lostSeriesControl,runSeries} from './lab-series.js';

const scenarios={
  smoke:{name:'Запуск и остановка',seconds:5},
  pause:{name:'Пауза и остановка',seconds:6},
  media:{name:'Тестовый канал',seconds:18,media:true},
  tempo:{name:'Смена темпа и ритма',seconds:24},
  history:{name:'История медиа',seconds:35,media:true}
};

const labels={
  player:['next replay ready frame wait','start ok error rate_limited cancelled'],
  handy:['connected info mode hamp_state slider_state slider_stroke settings_slider servertime hstp_clocksync '+
    'hsp_state hsp_setup hsp_play hsp_add hsp_stop hsp_flush buffer recovery_reason recovery profile_retry '+
    'profile_watch profile_write profile_setup',
    'ok network timeout transport expired size json invalid http_401 http_403 http_429 http_502 http_503 http_504 '+
    'http_other rejected device_timeout device_offline cancelled clock_gap buffer_empty started attempt stopped '+
    'waiting retry ready restored failed before_write unconfirmed late_ack confirmed']
};

export function telemetry(){
  const groups=new Map();
  let navigation;
  function record(key,ms,value=0){
    if(![ms,value].every(x=>Number.isFinite(x) && Math.abs(x)<=2**40))return;
    if(!groups.has(key)){
      if(groups.size>=128)return;
      groups.set(key,{count:0,values:[]});
    }
    const group=groups.get(key);
    group.count++;
    group.last_value=Math.round(value*100)/100;
    if(group.values.length===256)group.values.shift();
    group.values.push(Math.round(ms*100)/100);
  }
  function metric({component,operation,outcome,elapsed_ms=0,value=0}){
    if(!Object.hasOwn(labels,component))return;
    const [ops,outcomes]=labels[component];
    if(!ops.split(' ').includes(operation) || !outcomes.split(' ').includes(outcome))return;
    record([component,operation,outcome].join('.'),elapsed_ms,value);
    if(component==='player' && navigation){
      if(operation==='replay')navigation.loaded=outcome==='ok';
      if(operation==='frame' && outcome==='ok' && navigation.loaded){
        record(navigation.forward?'browser.forward.ok':'browser.back.ok',performance.now()-navigation.at);
        navigation=null;
      }
    }
  }
  function navigate(forward){
    navigation={forward,at:performance.now(),loaded:false};
  }
  function motion(frame){
    if(frame.handy_armed && !frame.handy_waiting && frame.beat?.moving && frame.handy_motion)
      record('browser.handy_motion.ok',0);
  }
  function snapshot(){
    return Object.fromEntries([...groups].map(([key,{count,values,last_value}])=>{
      const samples=values.length;
      const sorted=[...values].sort((a,b)=>a-b);
      const q=p=>sorted[Math.ceil(samples*p)-1];
      return [key,{count,samples,p50_ms:q(.5),p95_ms:q(.95),max_ms:q(1),last_value}];
    }));
  }
  return {record,metric,snapshot,navigate,motion};
}

const outcomes={complete:'Сценарий завершён',stopped:'Остановлено вручную',interrupted:'Управление прервано',
  rejected:'Запуск отклонён',incomplete:'Сценарий выполнен частично'};

function downloadButton(report,name,label='Скачать JSON'){
  const download=el('button',label,'primary');
  download.onclick=()=>{
    const link=el('a');
    link.href=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:'application/json'}));
    link.download=name;
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),1000);
  };
  return download;
}

// Only these fixed labels may leave the tab. Never copy exception messages or IDs.
const stages={
  live_socket:'Соединение с игровым сервером', engine_boot:'Загрузка движка',
  civet_link:'Подключение Civet', civet_socket:'Соединение с сервером Civet',
  civet_server:'Подтверждение сервера Civet', civet_notify:'Подписка Bluetooth',
  civet_write:'Команда Bluetooth', civet_samples:'Свежие отсчёты Civet',
  civet_uplink:'Подтверждение потока на сервере', civet_handoff:'Передача потока движку',
  handy_status:'Проверка Handy', audio:'Запуск аудио', ready:'Проверка условий запуска',
  grant:'Разрешение на тест', reservation:'Резервирование стенда',
  worker_start:'Инициализация движка', prepare:'Подготовка оборудования',
  running:'Выполнение сценария', closure:'Закрытие подключений', availability:'Готовность следующего шага',
  gone:'Подключение Civet потеряно', sync:'Подтверждение сервера', cloud:'Связь с Handy Cloud'
};

function reportDetails(report,index,series){
  const box=el(series?'details':'section',undefined,series?'section':'card diagnostic-report');
  const title=scenarios[report.scenario].name+' · '+report.duration_ms+' мс';
  if(series)box.append(el('summary',(index+1)+'. '+title+' · '+outcomes[report.outcome]));
  else box.append(el('h1',outcomes[report.outcome]),el('p',title));
  if(report.failure_stage)box.append(el('p','Сбой на этапе «'+stages[report.failure_stage]+'»'));
  if(report.transition)box.append(el('p','Серия остановлена · '+stages[report.transition]));
  const raw=JSON.stringify(report,null,2);
  const data=el('pre',raw);
  data.dataset.diagnosticReport='';
  const details=el('details');
  details.append(el('summary','Агрегаты браузера и сервера'),data);
  if(!report.stop_confirmed && report.handy)
    box.append(el('strong','Остановка Handy не подтверждена. Проверьте устройство.'));
  if(report.outcome==='incomplete')box.append(el('p','Не все ожидаемые события зарегистрированы. Проверьте отчёт.'));
  const table=el('table');
  const header=table.insertRow();
  for(const title of ['Операция','Вызовы','P95, мс','Макс., мс'])header.append(el('th',title));
  for(const [key,row] of Object.entries({...report.browser,...report.server})){
    const tr=table.insertRow();
    for(const text of [key,row.count,row.p95_ms,row.max_ms])tr.append(el('td',text));
  }
  box.append(table,details,downloadButton(report,series?'diagnostics-'+(index+1)+'.json':'diagnostics.json'));
  return box;
}

function showReports(main,plan,reports,back,retry,next,repeat){
  const box=plan.series?el('section',undefined,'card diagnostic-report'):reportDetails(reports[0],0,false);
  if(plan.series){
    box.dataset.labSummary='';
    const count=reports.filter(report=>report.outcome==='complete' && report.stop_confirmed).length;
    box.append(el('h1',count===plan.items.length?'Серия завершена':'Серия прервана'),
      el('p',deviceLabel(plan)+' · Завершено '+count+' из '+plan.items.length));
    if(reports.some(report=>report.handy && !report.stop_confirmed))
      box.append(el('strong','Остановка Handy не подтверждена. Проверьте устройство.'));
    reports.forEach((report,index)=>box.append(reportDetails(report,index,true)));
    const remaining=plan.items.slice(reports.length);
    if(remaining.length)box.append(el('p','Не запущены · '+remaining.map(id=>scenarios[id].name).join(', ')));
    box.append(downloadButton({scenarios:plan.items,reports},'diagnostics-series.json','Скачать все отчёты'));
  }
  const controls=el('div',undefined,'actions');
  const choose=el('button','Следующий тест');
  choose.dataset.labNext='';
  choose.onclick=next;
  const again=el('button',plan.series?'Повторить серию':'Повторить тест');
  again.dataset.labRepeat='';
  again.onclick=repeat;
  controls.append(choose,again,Object.assign(el('button','Новый запуск'),{onclick:retry}),
    Object.assign(el('button','К генераторам'),{onclick:back}));
  box.append(controls);
  main.replaceChildren(box);
}

function deviceLabel({handy,civet}){
  return [handy?'Handy':'',civet?'Civet':''].filter(Boolean).join(' и ') || 'Без устройств';
}

const limit=10;

export function openLab(main,status,api,account,back,retry){
  if(!document.querySelector('link[href="/diagnostic_lab.css"]')){
    document.head.append(Object.assign(el('link'),{rel:'stylesheet',href:'/diagnostic_lab.css'}));
  }
  let closeGame,disposed=false,active;
  const form=el('form',undefined,'card diagnostic-form');
  form.innerHTML=`
    <h1>Диагностика Stage</h1>
    <p>Выберите один сценарий или соберите серию. Отчёты доступны в этой вкладке.</p>
    <label class="field">Сценарий<select name="scenario"></select></label>
    <div class="choices">
      <button type="button" data-lab-add>Добавить в серию</button>
      <button type="button" data-lab-all>Все доступные</button>
    </div>
    <ol data-lab-queue hidden></ol>
    <div class="choices">
      <label class="toggle"><input type="checkbox" name="handy">Handy</label>
      <label class="toggle"><input type="checkbox" name="civet">Civet</label>
    </div>
    <p>Подключите устройства в аккаунте заранее. Для одиночного теста Civet можно подключить на следующем экране.</p>
    <small role="status"></small>
    <div class="actions"><button class="primary" data-lab-prepare>Подготовить запуск</button></div>`;
  const choice=form.elements.scenario;
  const queue=[];
  const list=form.querySelector('[data-lab-queue]');
  const prepare=form.querySelector('[data-lab-prepare]');
  const add=form.querySelector('[data-lab-add]');
  const all=form.querySelector('[data-lab-all]');
  const available=[];
  form.elements.civet.checked=civetDevice.state==='connected';
  for(const [id,s] of Object.entries(scenarios)){
    const option=new Option(s.name+' · '+s.seconds+' с',id);
    option.disabled=!status.scenarios.includes(id) || (s.media && !status.media);
    if(!option.disabled)available.push(id);
    choice.add(option);
  }
  const note=form.querySelector('small');
  function refresh(){
    list.hidden=!queue.length;
    list.replaceChildren(...queue.map((id,index)=>{
      const row=el('li');
      const remove=el('button','Убрать');
      remove.type='button';
      remove.setAttribute('aria-label','Убрать '+(index+1)+'. '+scenarios[id].name);
      remove.onclick=()=>{
        queue.splice(index,1);
        refresh();
      };
      row.append(el('span',scenarios[id].name+' · '+scenarios[id].seconds+' с'),remove);
      return row;
    }));
    add.disabled=queue.length>=limit || !available.includes(choice.value);
    all.disabled=queue.length+available.length>limit || !available.length;
    prepare.disabled=!status.available || (!queue.length && !available.includes(choice.value));
    prepare.textContent=queue.length?'Подготовить серию':'Подготовить запуск';
    note.textContent=status.busy?'Стенд занят или движок недоступен.':
      status.media?'Доступен отдельный тестовый канал.':'Тестовый канал недоступен.';
    if(queue.length)note.textContent+=' В серии '+queue.length+' из '+limit+' возможных запусков.';
    if(queue.length && form.elements.civet.checked && civetDevice.state!=='connected'){
      note.textContent='Подключите Civet в аккаунте перед серией.';
      prepare.disabled=true;
    }
  }
  add.onclick=()=>{
    queue.push(choice.value);
    refresh();
  };
  all.onclick=()=>{
    queue.push(...available);
    refresh();
  };
  choice.onchange=form.elements.civet.onchange=refresh;
  const unsubscribe=civetDevice.subscribe(refresh);
  if(!status.available)form.querySelector('.actions').append(Object.assign(el('button','Проверить снова'),{type:'button',onclick:retry}));
  form.onsubmit=event=>{
    event.preventDefault();
    refresh();
    if(prepare.disabled || !form.isConnected || disposed || active)return;
    const items=Object.freeze(queue.length?[...queue]:[choice.value]);
    const plan=Object.freeze({items,series:Boolean(queue.length),handy:form.elements.handy.checked,
      civet:form.elements.civet.checked});
    launch(plan);
  };

  async function launch(plan){
    if(disposed || active || document.hidden)return;
    const controller=new AbortController();
    active=controller;
    const {signal}=controller;
    const interrupt=()=>controller.abort();
    document.addEventListener('visibilitychange',()=>{if(document.hidden)interrupt();},{signal});
    window.addEventListener('pagehide',interrupt,{signal});
    if(plan.civet && civetDevice.state==='connected'){
      const stopWatching=civetDevice.subscribe(({state})=>{if(state!=='connected')interrupt();});
      signal.addEventListener('abort',stopWatching,{once:true});
    }
    let binding;
    function verify(body){
      if(!plan.handy)return;
      const {handy_connection,handy_stroke}=body;
      const next=JSON.stringify([handy_connection,handy_stroke?.lower,handy_stroke?.upper]);
      if(binding && next!==binding)throw Error('Подключение или диапазон Handy изменились.');
      binding=next;
    }
    const reports=await runSeries(plan,(scenario,index)=>new Promise(resolve=>{
      startStep(plan,scenario,index,signal,verify,resolve);
    }),async (scenario,signal)=>{
      const current=await api('diagnostic','GET',undefined,undefined,AbortSignal.any([signal,AbortSignal.timeout(5000)]));
      return current.available && current.scenarios.includes(scenario) && (!scenarios[scenario].media || current.media);
    },signal,(report,reason)=>{
      report.transition=reason;
      if(reason==='closure' && report.outcome==='complete')report.outcome='incomplete';
    });
    controller.abort();
    active=null;
    if(disposed)return;
    const next=()=>{
      queue.length=0;
      choice.value=reports.at(-1).scenario;
      form.elements.handy.checked=plan.handy;
      form.elements.civet.checked=plan.civet;
      main.replaceChildren(form);
      refresh();
      choice.focus();
    };
    const repeat=()=>{
      if(plan.series && plan.civet && civetDevice.state!=='connected'){
        next();
        queue.push(...plan.items);
        refresh();
      }else launch(plan);
    };
    showReports(main,plan,reports,back,retry,next,repeat);
  }

  function startStep(plan,scenario,index,seriesSignal,verify,resolve){
    const {handy,civet,series}=plan;
    const automatic=index>0;
    const options={scenario,handy,civet,ttl:65};
    const {seconds,name}=scenarios[scenario];
    const stats=telemetry();
    const beats_ms=[];
    const controller=new AbortController();
    const signal=controller.signal;
    const q=selector=>main.querySelector(selector);
    let issued=0,permit,loss,server={},lastFrame,lastSample,started,finished=false,booting=false;
    let timer,expiry,countdown,paused=false,scheduled=false,quiet=false,tempo,pattern;
    let pauseSent=false,unexpectedPause=false,movingSince,autoPause=false,autoStop=false,stopping=false;
    const entered=performance.now();
    let startAt=entered,phase='live_socket',phaseAt=entered,failure;
    function setStage(name){
      if(finished || failure || !Object.hasOwn(stages,name))return;
      phase=name;
      phaseAt=performance.now();
    }
    function captureFailure(name){
      if(finished || failure)return;
      failure=Object.hasOwn(stages,name)?name:phase;
      stats.record('browser.'+failure+'.failed',performance.now()-phaseAt);
    }
    const cancel=()=>{
      clearInterval(timer);
      clearTimeout(expiry);
      clearTimeout(countdown);
      controller.abort();
    };
    const current=()=>!signal.aborted && !seriesSignal.aborted && !document.hidden && !disposed;
    function end(outcome,confirmed=quiet){
      if(finished)return;
      finished=true;
      cancel();
      seriesSignal.removeEventListener('abort',interrupt);
      const closed=Promise.resolve(closeGame?.()).catch(()=>false);
      closeGame=null;
      if(series && !disposed){
        const stopWaiting=el('button','Стоп','lab-stop');
        stopWaiting.onclick=()=>active?.abort();
        main.replaceChildren(el('p','Проверяем завершение сценария…'),stopWaiting);
      }
      document.body.classList.remove('on-stage');
      const browser=stats.snapshot();
      if(outcome==='complete' && (unexpectedPause || !browser['browser.frame.ok'] || (scenario==='pause' && !paused)
          || (scenarios[scenario].media && !browser['player.frame.ok']) || (civet && !lastSample)
          || (scenario==='history' && (!browser['browser.back.ok'] || !browser['browser.forward.ok']))
          || (scenario==='tempo' && !browser['browser.tempo.ok'] && !browser['browser.pattern.ok'])
          || (scenario==='tempo' && handy && !browser['browser.stroke.ok'])
          || !confirmed || (handy && !(browser['browser.handy_motion.ok'] || browser['handy.hsp_play.ok']))))
        outcome='incomplete';
      const report={scenario,handy,civet,outcome,duration_ms:Math.round(performance.now()-(started??startAt)),
        total_ms:Math.round(performance.now()-entered),...(failure?{failure_stage:failure}:{}),
        stop_confirmed:confirmed,browser,server,beats_ms};
      resolve({report,closed});
    }
    function interrupt(){
      if(civet && civetDevice.state!=='connected')captureFailure('gone');
      if(booting && !disposed)loss();
      else end('interrupted',true);
    }
    seriesSignal.addEventListener('abort',interrupt,{once:true});
    function stop(scheduledStop){
      if(finished)return;
      if(!scheduledStop)scheduled=false;
      if(stopping)return;
      stopping=true;
      if(!booting){
        if(!series)return back();
        return end('stopped',true);
      }
      if(!started || q('[data-stop-session]').disabled)return loss();
      clearInterval(timer);
      clearTimeout(countdown);
      scheduled=scheduledStop;
      autoStop=true;
      q('[data-stop-session]').click();
      autoStop=false;
      countdown=setTimeout(()=>loss(),12000);
    }
    const diagnostic={
      selection:Object.freeze({handy,civet,series,automatic}),
      current,cancel,end,stage:setStage,captureFailure,
      metric(event){
        stats.metric(event);
        if(!series || !booting || finished)return;
        if((event.component==='player' && ['error','rate_limited'].includes(event.outcome)) ||
            (event.component==='handy' && (event.operation==='recovery_reason' || event.outcome==='failed'))){
          captureFailure(event.component==='handy'?'cloud':'running');
          loss();
        }
      },
      ready(){
        if(!automatic || !current() || issued || booting)return;
        issued=performance.now();
        q('[data-primary]').click();
      },
      fail(reason){
        if(!current())return;
        captureFailure(reason);
        if(booting)loss();
        else end('rejected',true);
      },
      onBeat(ms){
        if(beats_ms.length<1000 && Number.isFinite(ms))beats_ms.push(Math.round(performance.timeOrigin+ms));
      },
      onLoss(callback){loss=callback;},
      authorize(body){
        const allowed=issued && performance.now()-issued<20000;
        issued=0;
        consent.checked=false;
        if(!allowed || !current())throw Error('Подтвердите разовый запуск на свободном стенде.');
        if(Boolean(body.handy)!==handy || Boolean(body.civet_browser_link)!==civet || body.civet_mode!=='battle')
          throw Error('Проверьте выбранные устройства и отключите сервисный режим.');
        verify(body);
        booting=true;
        startAt=performance.now();
        line.hidden=true;
        clearTimeout(expiry);
        expiry=setTimeout(()=>{captureFailure();loss();},20000);
      },
      async permit(body){
        if(!current())throw Error('Запуск отменён');
        if(civet){
          setStage('civet_uplink');
          // The local BLE indicator can lead the server by several sample intervals.
          const deadline=performance.now()+5000;
          const check=AbortSignal.any([signal,AbortSignal.timeout(5000)]);
          while((await api('civet?summary=true','GET',undefined,undefined,check)).state!=='streaming'){
            if(!current() || performance.now()>=deadline)throw Error('Нет свежего потока Civet');
            await new Promise(resolve=>setTimeout(resolve,250));
          }
          if(!current())throw Error('Запуск отменён');
        }
        setStage('grant');
        const token=await api('diagnostic/permit','POST',{...options,ticket:body.ticket},undefined,
          AbortSignal.any([signal,AbortSignal.timeout(5000)]));
        if(!current())throw Error('Запуск отменён');
        permit=token.permit;
        clearTimeout(expiry);
        expiry=setTimeout(()=>loss(),options.ttl*1000);
      },
      sample(){
        const now=performance.now();
        stats.record('civet.sample.ok',lastSample?now-lastSample:0);
        lastSample=now;
      },
      batch(rows,events){
        stats.record('browser.rows.ok',0,rows);
        stats.record('browser.events.ok',0,events);
      },
      ack(ack,ms){
        stats.record('browser.sync.ok',ms);
        server=ack.metrics??{};
      },
      frame(frame){
        const now=performance.now();
        stats.motion(frame);
        if(series && started && lostSeriesControl(frame,handy)){
          loss();
          return;
        }
        if(lastFrame)stats.record('browser.frame.ok',now-lastFrame);
        lastFrame=now;
        if(frame.beat?.moving){
          const {bpm,pattern:next}=frame.beat;
          if(tempo && bpm && tempo!==bpm)stats.record('browser.tempo.ok',0,bpm);
          if(pattern && next && pattern!==next)stats.record('browser.pattern.ok',0);
          tempo=bpm;
          pattern=next;
        }
        if(frame.beat?.moving && (!handy || (frame.handy_armed && !frame.handy_waiting && frame.handy_motion))){
          if(!movingSince)stats.record('browser.motion.ok',0);
          movingSince??=now;
        }else movingSince=undefined;
        if(frame.state?.phase==='paused' && !paused){
          paused=true;
          unexpectedPause=!pauseSent;
          stats.record(unexpectedPause?'browser.pause.unexpected':'browser.pause.ok',0);
          if(series && unexpectedPause)loss();
        }
      },
      started(narrowStroke){
        setStage('running');
        started=performance.now();
        stats.record('browser.start.ok',started-startAt);
        let backAt=0,forward=false,narrowed=false;
        timer=setInterval(()=>{
          const now=performance.now(),elapsed=(now-started)/1000;
          const staleCivet=civet && now-(lastSample??started)>1500;
          if(!current() || staleCivet || now-(lastFrame??started)>2000){
            captureFailure(staleCivet?'civet_samples':'running');
            loss();
            return;
          }
          if(scenario==='pause' && movingSince && now-movingSince>=2000 && !pauseSent && !paused && !q('[data-pause]').disabled){
            pauseSent=true;
            autoPause=true;
            q('[data-pause]').click();
            autoPause=false;
          }
          if(scenario==='history' && elapsed>=19 && elapsed<seconds-5 && !backAt && !q('[data-prev-media]').disabled){
            backAt=now;
            stats.navigate(false);
            q('[data-prev-media]').click();
          }
          if(backAt && !forward && now-backAt>=4000 && !q('[data-next-media]').disabled){
            forward=true;
            stats.navigate(true);
            q('[data-next-media]').click();
          }
          if(scenario==='tempo' && handy && !paused && !narrowed && elapsed>=10){
            narrowed=true;
            narrowStroke().then(ok=>stats.record(ok?'browser.stroke.ok':'browser.stroke.skipped',performance.now()-now))
              .catch(()=>{stats.record('browser.stroke.error',performance.now()-now);loss();});
          }
          if(elapsed>=seconds && (scenario!=='pause' || paused || elapsed>=20))stop(true);
        },100);
      }
    };
    async function remote(path,method='GET',body,revision,requestSignal){
      if(path==='browser/start' || path==='browser/sync'){
        if(!permit)throw Error('Требуется разрешение');
        const result=await api(path,method,body,revision,requestSignal??AbortSignal.timeout(12000),permit);
        if(result.closed)quiet=Boolean(body.quiet && !body.unconfirmed);
        return result;
      }
      if(path==='settings/audio')return {};
      if(method!=='GET' && path!=='civet/disconnect')throw Error('Действие недоступно в диагностике');
      const result=await api(path,method,body,revision,requestSignal);
      return path==='handy' && !handy?{...result,ready:false,device:null,can_reconnect:false}:result;
    }
    document.body.classList.add('on-stage');
    main.replaceChildren();
    const item={id:'diagnostic',name,media:{sources:[],formats:[]}};
    closeGame=openGame(main,item,remote,()=>stop(false),()=>end(scheduled?'complete':'stopped'),()=>{},
      async()=>seconds+' с',{...account,diagnostic});
    const stage=q('.game-stage');
    stage.classList.add('diagnostic-stage');
    stage.toggleAttribute('data-lab-civet',civet);
    stage.toggleAttribute('data-lab-handy',handy);
    stage.toggleAttribute('data-lab-series',series);
    stage.toggleAttribute('data-lab-automatic',automatic);
    const consent=Object.assign(el('input'),{type:'checkbox'});
    consent.dataset.labConsent='';
    const line=el('label',undefined,'toggle lab-consent');
    line.append(consent,'Стенд свободен. Разрешаю '+(series?'автоматическую серию':'один запуск')+
      ' · '+deviceLabel(plan));
    if(handy && plan.items.includes('tempo'))line.append(' и сужение хода на 10% с каждой стороны');
    const primary=q('[data-primary]');
    if(series){
      const progress=el('small',(index+1)+' из '+plan.items.length+' · '+name,'glass lab-progress');
      progress.setAttribute('role','status');
      q('.top-right').append(progress);
      const list=el('ol',undefined,'lab-plan');
      for(const id of plan.items)list.append(el('li',scenarios[id].name+' · '+scenarios[id].seconds+' с'));
      primary.before(list);
      if(automatic){
        list.hidden=line.hidden=true;
        primary.before(el('p','Подготовка следующего сценария…','lab-preparing'));
        expiry=setTimeout(()=>diagnostic.fail(),20000);
      }
      q('[data-pause]').addEventListener('click',event=>{
        if(autoPause)return;
        event.preventDefault();
        event.stopImmediatePropagation();
        stop(false);
      },{capture:true,signal});
    }
    q('[data-stop-session]').addEventListener('click',()=>{
      if(autoStop)return;
      // A late server acknowledgement must never turn a manual finish into a scheduled one.
      stopping=true;
      scheduled=false;
      clearInterval(timer);
      clearTimeout(countdown);
      countdown=setTimeout(()=>loss(),12000);
    },{capture:true,signal});
    primary.before(line);
    consent.onclick=event=>{
      clearTimeout(countdown);
      issued=!automatic && event.isTrusted && consent.checked && current()?performance.now():0;
      if(!issued)consent.checked=false;
      else countdown=setTimeout(()=>{consent.checked=false;issued=0;},20000);
    };
    const abort=el('button','Стоп','lab-stop');
    abort.onclick=()=>stop(false);
    q('.top-right').append(abort);
  }
  main.append(form);
  return ()=>{
    disposed=true;
    unsubscribe();
    active?.abort();
    closeGame?.();
    document.body.classList.remove('on-stage');
  };
}
