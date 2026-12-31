import {openGame} from './game.js';
import {el} from './editor.js';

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
    'hsp_state hsp_setup hsp_play hsp_add hsp_stop hsp_flush buffer recovery_reason recovery profile_retry',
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

function showReport(main,report,back,retry){
  const box=el('section',undefined,'card diagnostic-report');
  const labels={complete:'Сценарий завершён',stopped:'Остановлено вручную',interrupted:'Управление прервано',
    rejected:'Запуск отклонён',incomplete:'Сценарий выполнен частично'};
  const raw=JSON.stringify(report,null,2);
  const data=el('pre',raw);
  data.dataset.diagnosticReport='';
  const details=el('details');
  details.append(el('summary','Агрегаты браузера и сервера'),data);
  box.append(el('h1',labels[report.outcome]),el('p',scenarios[report.scenario].name+' · '+report.duration_ms+' мс'));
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
  const controls=el('div',undefined,'actions');
  const download=el('button','Скачать JSON','primary');
  download.onclick=()=>{
    const link=el('a');
    link.href=URL.createObjectURL(new Blob([raw],{type:'application/json'}));
    link.download='diagnostics.json';
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),1000);
  };
  controls.append(download,Object.assign(el('button','Новый запуск'),{onclick:retry}),
    Object.assign(el('button','К генераторам'),{onclick:back}));
  box.append(table,details,controls);
  main.replaceChildren(box);
}

export function openLab(main,status,api,account,back,retry){
  if(!document.querySelector('link[href="/diagnostic_lab.css"]')){
    document.head.append(Object.assign(el('link'),{rel:'stylesheet',href:'/diagnostic_lab.css'}));
  }
  let closeGame,disposed=false;
  const form=el('form',undefined,'card diagnostic-form');
  form.innerHTML=`
    <h1>Диагностика Stage</h1>
    <p>Один короткий запуск в текущей вкладке. Результаты останутся только в отчёте.</p>
    <label class="field">Сценарий<select name="scenario"></select></label>
    <div class="choices">
      <label class="toggle"><input type="checkbox" name="handy">Handy</label>
      <label class="toggle"><input type="checkbox" name="civet">Civet</label>
    </div>
    <p>Без отметок запуск проходит вручную. Подключите Handy в аккаунте заранее. Civet можно подключить на следующем экране.</p>
    <small role="status"></small>
    <div class="actions"><button class="primary" data-lab-prepare>Подготовить запуск</button></div>`;
  const choice=form.elements.scenario;
  for(const [id,s] of Object.entries(scenarios)){
    const option=new Option(s.name+' · '+s.seconds+' с',id);
    option.disabled=s.media && !status.media;
    choice.add(option);
  }
  const note=form.querySelector('small');
  note.textContent=status.busy?'Стенд занят или движок недоступен.':
    status.media?'Доступен отдельный тестовый канал.':'Тестовый канал недоступен. Остальные сценарии работают без Telegram.';
  form.querySelector('[data-lab-prepare]').disabled=!status.available;
  if(!status.available)form.querySelector('.actions').append(Object.assign(el('button','Проверить снова'),{type:'button',onclick:retry}));
  form.onsubmit=event=>{
    event.preventDefault();
    if(!status.available || !form.isConnected || disposed)return;
    const scenario=choice.value;
    const handy=form.elements.handy.checked,civet=form.elements.civet.checked;
    const options={scenario,handy,civet,ttl:65};
    const {seconds,name}=scenarios[scenario];
    const stats=telemetry();
    const beats_ms=[];
    const controller=new AbortController();
    const signal=controller.signal;
    const q=selector=>main.querySelector(selector);
    let issued=0,permit,loss,server={},lastFrame,lastSample,started,finished=false,booting=false;
    let timer,expiry,countdown,paused=false,scheduled=false,quiet=false,tempo,pattern;
    let pauseSent=false,unexpectedPause=false;
    let startAt=performance.now();
    const cancel=()=>{
      clearInterval(timer);
      clearTimeout(expiry);
      clearTimeout(countdown);
      controller.abort();
    };
    const current=()=>!signal.aborted && !document.hidden && !disposed;
    function end(outcome,confirmed=quiet){
      if(disposed || finished)return;
      finished=true;
      cancel();
      closeGame?.();
      closeGame=null;
      document.body.classList.remove('on-stage');
      const browser=stats.snapshot();
      if(outcome==='complete' && (unexpectedPause || !browser['browser.frame.ok'] || (scenario==='pause' && !paused)
          || (scenarios[scenario].media && !browser['player.frame.ok']) || (civet && !lastSample)
          || (scenario==='history' && (!browser['browser.back.ok'] || !browser['browser.forward.ok']))
          || (scenario==='tempo' && !browser['browser.tempo.ok'] && !browser['browser.pattern.ok'])
          || (scenario==='tempo' && handy && !browser['browser.stroke.ok'])
          || (handy && (!confirmed || !(browser['browser.handy_motion.ok'] || browser['handy.hsp_play.ok'])))))
        outcome='incomplete';
      showReport(main,{scenario,handy,civet,outcome,duration_ms:Math.round(performance.now()-(started??startAt)),
        stop_confirmed:confirmed,browser,server,beats_ms},back,retry);
    }
    function stop(automatic){
      if(!booting)return back();
      if(!started || q('[data-stop-session]').disabled)return loss();
      clearInterval(timer);
      scheduled=automatic;
      q('.lab-stop').disabled=true;
      q('[data-stop-session]').click();
      countdown=setTimeout(()=>loss(),12000);
    }
    const diagnostic={
      metric:stats.metric,current,cancel,end,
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
        booting=true;
        startAt=performance.now();
        line.hidden=true;
        expiry=setTimeout(()=>loss(),20000);
      },
      async permit(body){
        if(!current())throw Error('Запуск отменён');
        if(civet){
          // The local BLE indicator can lead the server by several sample intervals.
          const deadline=performance.now()+3000;
          const check=AbortSignal.any([signal,AbortSignal.timeout(3000)]);
          while((await api('civet?summary=true','GET',undefined,undefined,check)).state!=='streaming'){
            if(!current() || performance.now()>=deadline)throw Error('Нет свежего потока Civet');
            await new Promise(resolve=>setTimeout(resolve,100));
          }
          if(!current())throw Error('Запуск отменён');
        }
        const token=await api('diagnostic/permit','POST',{...options,ticket:body.ticket},undefined,AbortSignal.timeout(5000));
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
        if(lastFrame)stats.record('browser.frame.ok',now-lastFrame);
        lastFrame=now;
        if(frame.beat?.moving){
          const {bpm,pattern:next}=frame.beat;
          if(tempo && bpm && tempo!==bpm)stats.record('browser.tempo.ok',0,bpm);
          if(pattern && next && pattern!==next)stats.record('browser.pattern.ok',0);
          tempo=bpm;
          pattern=next;
        }
        if(frame.state?.phase==='paused' && !paused){
          paused=true;
          unexpectedPause=!pauseSent;
          stats.record(unexpectedPause?'browser.pause.unexpected':'browser.pause.ok',0);
        }
      },
      started(narrowStroke){
        started=performance.now();
        stats.record('browser.start.ok',started-startAt);
        let backAt=0,forward=false,narrowed=false;
        timer=setInterval(()=>{
          const now=performance.now(),elapsed=(now-started)/1000;
          if(!current() || (civet && now-(lastSample??started)>1500) || now-(lastFrame??started)>2000){
            loss();
            return;
          }
          if(scenario==='pause' && elapsed>=2 && !pauseSent && !paused && !q('[data-pause]').disabled){
            pauseSent=true;
            q('[data-pause]').click();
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
          if(elapsed>=seconds)stop(true);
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
    closeGame=openGame(main,item,remote,back,()=>end(scheduled?'complete':'stopped'),()=>{},
      async()=>seconds+' с',{...account,diagnostic});
    const stage=q('.game-stage');
    stage.classList.add('diagnostic-stage');
    stage.toggleAttribute('data-lab-civet',civet);
    stage.toggleAttribute('data-lab-handy',handy);
    const consent=Object.assign(el('input'),{type:'checkbox'});
    consent.dataset.labConsent='';
    const line=el('label',undefined,'toggle lab-consent');
    line.append(consent,'Стенд свободен. Разрешаю один запуск '+(handy||civet?'с '+[handy?'Handy':'',civet?'Civet':''].filter(Boolean).join(' и '):'без устройств'));
    if(handy && scenario==='tempo')line.append(' и сужение хода на 10% с каждой стороны');
    q('[data-primary]').before(line);
    consent.onclick=event=>{
      clearTimeout(countdown);
      issued=event.isTrusted && consent.checked && current()?performance.now():0;
      if(!issued)consent.checked=false;
      else countdown=setTimeout(()=>{consent.checked=false;issued=0;},20000);
    };
    document.addEventListener('visibilitychange',()=>{
      if(document.hidden){issued=0;consent.checked=false;loss();}
    },{signal});
    window.addEventListener('pagehide',()=>loss(),{signal});
    const abort=el('button','Стоп','lab-stop');
    abort.onclick=()=>stop(false);
    q('.top-right').append(abort);
  };
  main.append(form);
  return ()=>{disposed=true;closeGame?.();document.body.classList.remove('on-stage');};
}
