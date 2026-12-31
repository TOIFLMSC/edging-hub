import {el} from './editor.js';
import {civetCalibration} from './civet-calibration.js';
import {civetBluetooth} from './civet-bluetooth.js';

const states={disconnected:'Не подключён',scanning:'Поиск…',connecting:'Подключение…',
  waiting:'Ожидание данных',streaming:'Поток активен',stale:'Нет актуального давления',error:'Ошибка подключения'};
// This timeout covers panel status responses, not the live sensor or Handy safety deadline.
const panelStatusTimeout=1000;

export function civetPanel(api, button, getTicket, getGame, usesHandy, account,updateMotion) {
  const panel=el('section',undefined,'glass civet-panel');
  panel.id='game-civet';
  panel.hidden=true;
  panel.setAttribute('aria-label','Civet');
  panel.innerHTML=`
    <div class="civet-readout"><div><span data-ble-label hidden>Bluetooth · </span><span data-civet-status role="status"></span></div><span data-civet-network hidden></span><span data-civet-pressure></span></div>
    <canvas width="280" height="78" aria-label="График давления Civet" hidden></canvas>
    <div class="civet-actions">
      <button type="button" data-scan>Найти Civet</button>
      <select aria-label="Датчик Civet" hidden></select>
      <button type="button" data-connect hidden>Подключить</button>
      <button type="button" data-disconnect hidden>Отключить</button>
    </div>
    <label class="toggle" data-civet-recording-label hidden><input type="checkbox" data-civet-recording>Записывать давление Civet</label>
    <label class="toggle" data-civet-service-label hidden><input type="checkbox" data-civet-service disabled>Сервисная сессия Civet</label>
    <small data-wave-info hidden>Wave v2 и v2.1 · Только запись. Edge подтверждаешь вручную.</small>
    <label class="toggle" data-civet-blind-label hidden><input type="checkbox" data-civet-blind>Слепой контрольный прогон</label>
    <label class="field" data-civet-mode-label><span>Режим Civet</span><select data-civet-use>
      <option value="record">Запись</option><option value="prompt">Подсказки</option>
      <option value="auto">Авто-Да по проверенному профилю</option></select></label>
    <small data-civet-recording-status role="status"></small><small data-civet-error role="status"></small>`;
  const q=selector=>panel.querySelector(selector);
  const select=q('select[aria-label="Датчик Civet"]'), graph=q('canvas'), status=q('[data-civet-status]'), error=q('[data-civet-error]');
  const pressure=q('[data-civet-pressure]');
  const recording=q('[data-civet-recording]'), service=q('[data-civet-service]');
  const blind=q('[data-civet-blind]');
  const connect=q('[data-connect]'), disconnect=q('[data-disconnect]'), scan=q('[data-scan]');
  let activeGame=false, busy=false, timer, expiry, epoch=0, available=false, current=null, observedAt=0;
  let statusLatency=0;
  let selectedId='', browserMode=false;
  const network=q('[data-civet-network]'), bleLabel=q('[data-ble-label]');
  let frame=null,drawn=null;
  const bluetooth=civetBluetooth(account,getTicket,localReading);
  const use=q('[data-civet-use]');
  const calibration=civetCalibration(api,getTicket,getGame,usesHandy);
  calibration.settings.firstElementChild.after(q('[data-civet-mode-label]'));
  panel.append(calibration.root);
  calibration.update(false,false,false);
  service.onchange=()=>{if (current) render(current,{received:false});};

  function text(node,value) { if (node.textContent!==value) node.textContent=value; }

  function renderGraph(samples) {
    graph.hidden=samples.length<2;
    if (graph.hidden) return;
    const context=graph.getContext('2d');
    const pressures=samples.map(sample=>sample.pressure_kpa);
    const low=Math.min(...pressures), high=Math.max(...pressures);
    const start=samples[0].received_ns, span=Math.max(1,samples.at(-1).received_ns-start);
    context.clearRect(0,0,graph.width,graph.height);
    context.strokeStyle='#9fd9f7';
    context.lineWidth=2;
    context.beginPath();
    for (const [index,sample] of samples.entries()) {
      const x=2+(graph.width-4)*(sample.received_ns-start)/span;
      const y=graph.height-6-(graph.height-12)*(sample.pressure_kpa-low+.02)/Math.max(.04,high-low+.04);
      if (!index) context.moveTo(x,y); else context.lineTo(x,y);
    }
    context.stroke();
  }

  function sampleAge(data) {
    return data?.sample ? data.age_ms+statusLatency+performance.now()-observedAt : null;
  }

  function sampleLabel(data) {
    const age=sampleAge(data);
    if (age===null) return '';
    const value=data.sample.pressure_kpa.toLocaleString('ru',{minimumFractionDigits:2,maximumFractionDigits:2});
    const delay=age<1000 ? Math.floor(age)+' мс' : (age/1000).toLocaleString('ru',{maximumFractionDigits:1})+' с';
    return value+' кПа · '+delay+' назад';
  }

  function staleReading(data) {
    if (bluetooth.local?.active) {localReading();return;}
    text(status,(data?.source==='simulator'?'Симулятор · ':'')+states.stale);
    text(pressure,sampleLabel(data));
    graph.classList.add('stale');
  }

  function localReading(){
    const local=bluetooth.local;
    network.hidden=bleLabel.hidden=!local?.active;
    if (!local?.active) {
      if (drawn) {
        graph.hidden=true;
        text(status,states.disconnected);
        text(pressure,'');
        updateMotion(null);
      }
      drawn=null;
      return;
    }
    clearTimeout(expiry);
    const sample=local.sample, fresh=local.status==='streaming';
    const age=sample?Math.max(0,performance.now()-sample.at):Infinity;
    const show=frame?.control && frame.civet_motion && !frame.civet_blind && !frame.civet_refill;
    updateMotion(show?{epoch:local,sample:fresh?sample:null,age_ms:age,scale:local.scale}:null,age);
    if (panel.hidden || frame?.civet_blind) return;
    scan.hidden=local.status!=='stale';
    if (!scan.hidden) {
      text(scan,'Переподключить');
      scan.setAttribute('aria-label','Переподключить Civet');
    }
    text(status,states[local.status]);
    const saved=frame?.browser_network<4000?'на связи':'задержка';
    text(network,'Сервер · '+(frame?.browser_local?saved:local.network));
    text(pressure,sample?sample.pressure_kpa.toLocaleString('ru',{minimumFractionDigits:2,maximumFractionDigits:2})
      +' кПа · '+Math.floor(age)+' мс назад':'');
    graph.classList.toggle('stale',!fresh);
    if (sample!==drawn || graph.hidden) {
      drawn=sample;
      if (sample) renderGraph(local.samples);
      else graph.hidden=true;
    }
  }

  function render(data,{received=true,requestedAt=performance.now()}={}) {
    if (received) {
      const now=performance.now();
      if (requestedAt<observedAt) return;
      if (now-requestedAt>=panelStatusTimeout) {
        if (!current) staleReading(null);
        return;
      }
      current=data;
      observedAt=now;
      statusLatency=now-requestedAt;
    }
    clearTimeout(expiry);
    const local=bluetooth.local?.active;
    const connected=local || ['waiting','streaming','stale'].includes(data.state);
    const timeUntilStatusExpires=panelStatusTimeout-(performance.now()-observedAt);
    const timely=connected && data.state!=='stale' && data.sample && timeUntilStatusExpires>0;
    const fresh=timely && data.state==='streaming' && data.sample.quality==='fresh';
    if (!local) {
      text(status,(data.source==='simulator'?'Симулятор · ':'')+states[data.state]);
      text(pressure,timely?(fresh?'':'Диагностический отсчёт: ')+sampleLabel(data):'');
    }
    text(q('[data-civet-recording-status]'),data.recording_error ?? (data.recording?'Идёт запись':''));
    recording.checked=data.recording_enabled;
    recording.disabled=Boolean(frame?.browser_local && activeGame);
    service.disabled=activeGame || !connected || !recording.checked;
    if (!connected || !recording.checked) service.checked=false;
    q('[data-civet-recording-label]').hidden=!connected && !activeGame;
    q('[data-civet-service-label]').hidden=!connected || activeGame || !recording.checked;
    q('[data-civet-blind-label]').hidden=!service.checked || activeGame;
    use.disabled=activeGame || service.checked;
    q('[data-civet-mode-label]').hidden=service.checked;
    q('[data-wave-info]').hidden=activeGame || !service.checked;
    calibration.update(connected,activeGame,service.checked);
    calibration.settings.hidden=Boolean(frame?.browser_local && activeGame);
    const reconnecting=browserMode && (local?bluetooth.local.status==='stale':data.state==='stale');
    scan.hidden=connected && !reconnecting;
    text(scan,reconnecting ? 'Переподключить' : browserMode ? 'Подключить Civet по Bluetooth' : 'Найти Civet');
    if (reconnecting) scan.setAttribute('aria-label','Переподключить Civet');
    else scan.removeAttribute('aria-label');
    select.hidden=connect.hidden=browserMode || connected || select.options.length<2;
    disconnect.hidden=!connected && !(browserMode && bluetooth.expectedLink);
    if (local) {localReading();return;}
    if (fresh) renderGraph(data.samples);
    else if (!connected) renderGraph([]);
    graph.classList.toggle('stale',!fresh);
    if (timely && !panel.hidden) expiry=setTimeout(()=>staleReading(data),timeUntilStatusExpires);
    else if (connected && (data.state==='stale' || timeUntilStatusExpires<=0)) staleReading(data);
  }

  async function refresh(revision) {
    try {
      if (!busy) {
        const requestedAt=performance.now();
        const data=await api(bluetooth.local?.active?'civet?summary=true':'civet');
        if (revision===epoch && !busy) render(data,{requestedAt});
      }
    } catch (err) {
      if (revision===epoch) {
        staleReading(current);
        text(error,err.message);
      }
    } finally {
      if (revision===epoch && !panel.hidden) timer=setTimeout(()=>refresh(revision),bluetooth.local?.active?900:300);
    }
  }
  function show(open) {
    panel.hidden=!open;
    button.setAttribute('aria-expanded',String(open));
    ++epoch;
    clearTimeout(timer);
    clearTimeout(expiry);
    if (open) {
      if (current) render(current,{received:false});
      refresh(epoch);
    }
  }
  async function act(fn) {
    if (busy) return;
    busy=true;
    scan.disabled=connect.disabled=disconnect.disabled=recording.disabled=true;
    text(error,'');
    try { await fn(); } catch (err) { text(error,err.message); }
    finally {
      scan.disabled=disconnect.disabled=recording.disabled=false;
      connect.disabled=!select.value;
      busy=false;
    }
  }
  const auth=()=>({ticket:getTicket()});
  scan.onclick=()=>act(async()=>{
    if (browserMode) {
      await bluetooth.connect({reuse:bluetooth.local?.status==='stale' || current?.state==='stale'});
      render(await api('civet'));
      return;
    }
    const {devices,error:message,selected_id:confirmedId}=await api('civet/scan','POST',auth());
    const placeholder=new Option('Выберите датчик','');
    placeholder.disabled=true;
    select.replaceChildren(placeholder,...devices.map(device=>new Option(device.name,device.id)));
    if (!selectedId && confirmedId) selectedId=confirmedId;
    if (!selectedId && devices.length===1) selectedId=devices[0].id;
    select.value=devices.some(device=>device.id===selectedId) ? selectedId : '';
    select.hidden=connect.hidden=!devices.length;
    text(error,message ?? (devices.length?'':'Civet не найден'));
  });
  select.onchange=()=>{
    selectedId=select.value;
    connect.disabled=!selectedId || busy;
  };
  connect.onclick=()=>act(async()=> {
    const data=await api('civet/connect','POST',{...auth(),device_id:select.value});
    render(data);
    text(error,data.error ?? '');
  });
  disconnect.onclick=()=>act(async()=>{
    const result=await api('civet/disconnect','POST',auth());
    if (browserMode) bluetooth.close();
    render(result);
  });
  recording.onchange=()=>act(async()=>{
    render(await api('civet/recording','PUT',{...auth(),enabled:recording.checked}));
  });
  button.onclick=()=>show(panel.hidden);
  return {
    panel,
    get streaming(){return bluetooth.local?.status==='streaming' && Boolean(bluetooth.expectedLink);},
    async attach(){
      if (!browserMode || !available || busy) return false;
      busy=scan.disabled=true;
      try {
        if (!await bluetooth.connect({automatic:true})) return false;
        const link=bluetooth.local;
        account?.diagnostic?.stage('civet_samples');
        const deadline=performance.now()+(account?.diagnostic?5000:3500);
        while (link && link===bluetooth.local && link.status!=='streaming' && performance.now()<deadline)
          await new Promise(resolve=>setTimeout(resolve,60));
        return Boolean(link && link===bluetooth.local && link.status==='streaming' && bluetooth.expectedLink);
      } finally { busy=scan.disabled=false; }
    },
    get localActive(){return Boolean(bluetooth.local?.active);},
    handoff:(...args)=>bluetooth.handoff(...args),
    reset:()=>bluetooth.reset(),
    show,
    startOptions:()=>({civet_mode:available && service.checked ? 'service' : 'battle',
      civet_blind:blind.checked,civet_use:available && !service.checked?use.value:'record',
      ...(browserMode && bluetooth.expectedLink ? {civet_browser_link:bluetooth.expectedLink} : {})}),
    reconnect:()=>browserMode ? bluetooth.connect({reuse:true}) : api('civet/refill/reconnect','POST',auth()),
    close:()=>bluetooth.close(),
    update(visible, playing, browser=false, binding=null, data=null) {
      frame=data;
      if (data && bluetooth.local) bluetooth.local.update(data);
      browserMode=browser;
      bluetooth.updateBinding(binding);
      available=visible;
      button.hidden=!visible;
      if (!visible && !panel.hidden) show(false);
      localReading();
      if (playing!==activeGame) {
        activeGame=playing;
        if (playing && !panel.hidden) show(false);
        if (current) render(current,{received:false});
      }
    },
  };
}

export function civetMotion(root) {
  const value=root.querySelector('[data-civet-value]');
  let generation=-1, sequence=-1, expiry, deadline=0, epoch=null;
  function unavailable() {
    root.classList.remove('fresh');
    value.textContent='Нет данных';
  }
  return (data,estimatedAge=null)=>{
    clearTimeout(expiry);
    root.hidden=!data;
    if (!data) {unavailable();return;}
    if (data.epoch!==epoch) {
      epoch=data.epoch;
      generation=sequence=-1;
      deadline=0;
    }
    const sample=data.sample;
    const now=performance.now();
    const age=estimatedAge===null ? Infinity : Math.max(data.age_ms,estimatedAge);
    if (!sample || age>=500) {unavailable();return;}
    if (sample.generation<generation || (sample.generation===generation && sample.local_seq<sequence)) {
      unavailable();
      return;
    }
    const limit=now+500-age;
    deadline=sample.generation===generation && sample.local_seq===sequence ? Math.min(deadline,limit) : limit;
    if (deadline<=now) {unavailable();return;}
    generation=sample.generation;
    sequence=sample.local_seq;
    root.classList.add('fresh');
    value.textContent=sample.pressure_kpa.toLocaleString('ru',{minimumFractionDigits:2,maximumFractionDigits:2})+' кПа';
    if (data.scale) {
      const compression=Math.max(0,Math.min(1,(sample.pressure_kpa-data.scale.baseline_kpa)/data.scale.span_kpa));
      root.style.setProperty('--civet-compression',String(compression));
    } else root.style.setProperty('--civet-compression','0');
    expiry=setTimeout(unavailable,deadline-now);
  };
}
