import {el} from './editor.js';

const prefix='civet/calibration/';
const format=new Intl.NumberFormat('ru',{minimumFractionDigits:2,maximumFractionDigits:3});
export const civetAlgorithmNames={fast:'Быстрый порог',peaks:'Накопитель пиков',local:'Локальный фон'};

function labeled(title, input) {
  const label=el('label',undefined,'field');
  label.append(el('span',title),input);
  return label;
}

const numeric=[
  ['baseline_kpa','Фон, кПа',0,'any'],['noise_kpa','Шум фона, кПа',.02,'any'],
  ['threshold_kpa','Верхний порог, кПа',.60,.01],['release_kpa','Порог отпускания, кПа',.25,.01],
  ['hold_ms','Выдержка, мс',0,1],['recovery_ms','Восстановление, мс',250,1],
  ['peak_height_kpa','Высота пика, кПа',.20,.01],['peak_reversal_kpa','Спад для подтверждения, кПа',.08,.01],
  ['peak_tau_s','Затухание, с',2,.1],['peak_sum_kpa','Порог накопителя, кПа',.65,.01],
  ['local_rise_kpa','Подъём над локальным фоном, кПа',.15,.01],
  ['local_speed_kpa_s','Скорость подъёма, кПа/с',.10,.01],
  ['local_hold_ms','Удержание подъёма, мс',300,1],
];

export function civetCalibration(api,getTicket,getGame,usesHandy) {
  const root=el('div',undefined,'civet-calibration');
  const quick=el('details'), settings=el('details'), edit=el('details'), form=el('fieldset');
  const quickStatus=el('p',undefined,'civet-feedback'), status=el('p',undefined,'civet-feedback');
  const profile=el('select'), opts={}, setup={};
  quickStatus.setAttribute('role','status');
  status.setAttribute('role','status');
  quick.append(el('summary','Калибровка'));
  settings.append(el('summary','Настройки Civet'));
  edit.append(el('summary','Параметры профиля'));
  for (const [key,title] of [['name','Название установки'],['probe','Насадка'],
    ['dimensions','Размеры без воздуха'],['posture','Положение тела']]) {
    const input=el('input');
    input.maxLength=80;
    setup[key]=input;
    form.append(labeled(title,input));
  }
  setup.name.value='Civet';
  const pumps=el('input'), handy=el('input'), purpose=el('select'), algorithm=el('select');
  Object.assign(pumps,{type:'number',min:'0',max:'99',step:'1'});
  handy.type='checkbox';
  purpose.replaceChildren(new Option('Авто-Да','edge'),new Option('Ранний стоп','early'));
  algorithm.replaceChildren(...Object.entries(civetAlgorithmNames).map(([key,title])=>new Option(title,key)));
  form.append(labeled('Качки (если применимо)',pumps),labeled('Калибровка с Handy',handy),
    labeled('Назначение',purpose),labeled('Алгоритм',algorithm));
  for (const [key,title,initial,step] of numeric) {
    const input=el('input');
    Object.assign(input,{type:'number',step:String(step),value:String(initial),required:true});
    opts[key]=input;
    form.append(labeled(title,input));
  }
  function updateAlgorithm() {
    const local=algorithm.querySelector('option[value="local"]');
    local.disabled=purpose.value!=='edge';
    if (local.disabled && algorithm.value==='local') algorithm.value='fast';
    for (const [key,input] of Object.entries(opts)) {
      if (key.startsWith('local_')) input.parentElement.hidden=algorithm.value!=='local';
    }
  }
  purpose.onchange=algorithm.onchange=updateAlgorithm;
  updateAlgorithm();
  edit.append(form);
  const groups=el('details'), output=el('div');
  groups.append(el('summary','Сравнить полные записи'));
  let latestAudit=null, catalogLoaded=false, profiles=[], applied={}, active=false, service=false;
  let profileLoad=0;
  const selectors={};

  function action(title, fn, feedback=status) {
    const control=el('button',title);
    control.type='button';
    control.onclick=async()=>{
      control.disabled=true;
      feedback.textContent='';
      try {await fn();} catch(err) {feedback.textContent=err.message;}
      finally {control.disabled=false;}
    };
    return control;
  }
  const payload=()=>({ticket:getTicket()});

  function fill(item) {
    if (!item) return;
    for (const [key,input] of Object.entries(setup)) input.value=item.setup[key] ?? '';
    for (const [key,,initial] of numeric) opts[key].value=item.parameters[key] ?? initial;
    pumps.value=item.setup.pumps ?? '';
    handy.checked=item.setup.with_handy;
    purpose.value=item.purpose;
    algorithm.value=item.algorithm;
    updateAlgorithm();
  }

  const selectedProfile=()=>profiles.find(item=>item.id===profile.value);
  function showProfiles(selected=profile.value) {
    profile.replaceChildren(new Option('Выберите ревизию',''),...profiles.map(item=>
      new Option(item.setup.name+' · '+(item.purpose==='edge'?'Авто-Да':'Ранний стоп')+
        ' · '+format.format(item.parameters.baseline_kpa)+' кПа'+
        (applied[item.purpose]===item.id?' · текущая':''),item.id)));
    profile.value=profiles.some(item=>item.id===selected)?selected:'';
  }
  async function load() {
    const request=++profileLoad;
    const data=await api(prefix+'profiles');
    if (request!==profileLoad) return;
    profiles=data.profiles;
    applied=data.active;
    showProfiles();
  }
  profile.onchange=()=>{
    latestAudit=null;
    fill(selectedProfile());
  };

  function draftSetup(withHandy) {
    const fields=Object.fromEntries(Object.entries(setup).map(([key,input])=>[key,input.value.trim()]));
    return {...fields,name:fields.name || 'Civet',pumps:pumps.value===''?null:pumps.valueAsNumber,with_handy:withHandy};
  }

  function draft(withHandy, measure=false) {
    const parameters={};
    for (const [key,,initial] of numeric) {
      const input=opts[key];
      if (measure && ['baseline_kpa','noise_kpa'].includes(key)
          || algorithm.value!=='local' && key.startsWith('local_')) {
        parameters[key]=initial;
        continue;
      }
      if (!input.checkValidity()) {
        settings.open=edit.open=true;
        input.reportValidity();
        throw Error('Проверь параметры профиля');
      }
      parameters[key]=input.valueAsNumber;
    }
    return {setup:draftSetup(withHandy),parameters,purpose:purpose.value,algorithm:algorithm.value};
  }

  async function save(draft, useReference) {
    const controls=[form,profile,measure,saveRevision,apply,tryLive,zero];
    for (const control of controls) control.disabled=true;
    try {
      const item=await api(prefix+'profiles','POST',{...payload(),draft,use_reference:useReference});
      ++profileLoad;
      latestAudit=null;
      fill(item);
      profiles=[item,...profiles.filter(profile=>profile.id!==item.id)];
      showProfiles(item.id);
      if (settings.open) refreshProfiles();
      return item;
    } finally {
      for (const control of controls) control.disabled=false;
    }
  }

  const measure=action('Снять фон и сохранить',async()=>{
    const item=await save(draft(usesHandy(),true),true);
    quickStatus.textContent='Фон сохранён · '+format.format(item.parameters.baseline_kpa)+' кПа'+
      (item.reference?' · разброс '+format.format(item.reference.noise_span_kpa)+' кПа'+
        ' · дрейф '+format.format(item.reference.drift_kpa)+' кПа':'');
    status.textContent='';
  },quickStatus);
  quick.append(el('p','Побудь спокойно 25 секунд в рабочем положении.'),measure,quickStatus);

  for (const [key,title] of [['train','Для настройки'],['compare','Для сравнения'],['control','Слепой контроль']]) {
    const list=el('select');
    list.multiple=true;
    list.size=4;
    selectors[key]=list;
    groups.append(labeled(title,list));
  }
  async function loadSessions() {
    const items=await api(prefix+'sessions');
    for (const list of Object.values(selectors)) list.replaceChildren(...items.map(item=>
      new Option((item.mode==='service'?'Сервисная':'Боевая')+' · '+item.game_id.slice(0,8)+
        ' · '+(item.status==='complete'?'полная':'неполная'),item.game_id)));
    catalogLoaded=true;
  }
  groups.addEventListener('toggle',()=>{if (groups.open && !catalogLoaded) loadSessions().catch(err=>{status.textContent=err.message;});});

  function showResults(data) {
    output.replaceChildren(el('p',data.qualified?'Ревизия прошла контроль авто-Да.'
      :'Для автоматического действия пока нет подтверждённого допуска.'));
    for (const [role, records] of Object.entries(data.roles)) {
      for (const record of records) {
        output.append(el('h4',record.game_id.slice(0,8)+' · '+({train:'Настройка',compare:'Сравнение',control:'Контроль'})[role]));
        for (const [name,r] of Object.entries(record.result)) {
          output.append(el('p',civetAlgorithmNames[name]+
            ' · вовремя '+r.timely+' · поздно '+r.late+' · пропуски '+r.miss+' · ложные '+r.false+
            ' · без оценки '+r.unassessable));
        }
        if (record.preview?.length) output.append(replayChart(record));
        if (record.late?.hypotheses.length) {
          output.append(el('p','Пробные сигналы 2.0 · '+record.late.hypotheses.length+
            ' · ручных исходов '+record.late.annotations.length));
        }
      }
    }
  }

  groups.append(action('Обновить записи',loadSessions),action('Сравнить детекторы',async()=>{
    if (!profile.value) throw Error('Выберите ревизию Civet');
    const roles=Object.fromEntries(Object.entries(selectors).map(([key,list])=>
      [key,Array.from(list.selectedOptions,option=>option.value)]));
    latestAudit=await api(prefix+'compare','POST',{profile_id:profile.value,...roles});
    showResults(latestAudit);
  }),output);
  const zero=action('Сбросить ноль без насадки',async()=>{
    if (!window.confirm('Насадка отсоединена от датчика, а Handy полностью остановлена?')) return;
    await api(prefix+'zero','POST',{...payload(),probe_disconnected:true,output_stopped:true});
    status.textContent='Команда отправлена. Проверь показание без насадки после восстановления потока.';
  });
  const saveRevision=action('Сохранить ревизию',async()=>{
    await save(draft(handy.checked),false);
    status.textContent='Ревизия сохранена';
  });
  edit.append(saveRevision);
  const apply=action('Применить для новых сессий',async()=>{
    if (!profile.value) throw Error('Выберите ревизию Civet');
    await api(prefix+'apply','POST',{...payload(),profile_id:profile.value,
      audit_id:latestAudit?.profile_id===profile.value ? latestAudit.id : null});
    await load();
    status.textContent='Профиль выбран для следующих сессий';
  });
  const tryLive=action('Испытать в текущей сессии',async()=>{
    if (!profile.value || !active) throw Error('Выберите ревизию и начните сессию');
    await api(prefix+'apply','POST',{...payload(),profile_id:profile.value,live:true,game:getGame()});
    status.textContent='Ревизия текущей сессии работает в режиме подсказок';
  });
  settings.append(labeled('Ревизия профиля',profile),apply,tryLive,edit,groups,zero,status);
  root.append(quick,settings);
  function refreshProfiles() {
    load().catch(err=>{status.textContent=err.message;});
  }
  settings.addEventListener('toggle',()=>{if (settings.open) refreshProfiles();});
  return {root,settings,update(connected,playing,isService) {
    quick.hidden=!connected || playing;
    if (isService && !service && !playing) quick.open=true;
    if (playing && !active) settings.open=false;
    if (!selectedProfile() && !edit.open) handy.checked=usesHandy();
    zero.hidden=!connected || playing;
    tryLive.hidden=!playing;
    active=playing;
    service=isService;
  }};
}

export function civetMarkers(api,getTicket,getGame,estimate) {
  const group=el('div',undefined,'civet-marks');
  group.hidden=true;
  group.setAttribute('role','group');
  group.setAttribute('aria-label','Калибровочные метки');
  const buttons=el('div'), status=el('small','Метка перед действием');
  status.setAttribute('role','status');
  let latestMark=0;
  for (const [kind,title,short] of [['rest','Покой'],['short','Короткий импульс','Короткий'],
    ['long','Длинный импульс','Длинный'],['movement','Движение'],
    ['motion_stop','Остановился'],['motion_resume','Продолжил']]) {
    const mark=el('button',short ?? title);
    mark.type='button';
    mark.setAttribute('aria-label',title);
    mark.onclick=async event=>{
      if (mark.getAttribute('aria-disabled')==='true') return;
      mark.setAttribute('aria-disabled','true');
      const sequence=++latestMark;
      status.textContent='Сохраняем метку…';
      try {
        await api(prefix+'marker','POST',{ticket:getTicket(),kind,game:getGame(),input_clock:estimate(event.timeStamp)});
        if (sequence===latestMark) status.textContent='Записано: '+title.toLowerCase();
      } catch(err) {status.textContent=title+' · '+err.message;}
      finally {mark.removeAttribute('aria-disabled');}
    };
    buttons.append(mark);
  }
  group.append(status,buttons);
  return group;
}

function replayChart(record) {
  const chart=el('canvas');
  Object.assign(chart,{width:280,height:100});
  chart.setAttribute('aria-label','Давление и ручные метки на записи');
  const c=chart.getContext('2d');
  const values=record.preview.map(point=>point[1]);
  const min=Math.min(...values),max=Math.max(...values);
  const begin=record.preview[0][0], extent=Math.max(1,record.preview.at(-1)[0]-begin);
  const x=at=>4+272*(at-begin)/extent;
  c.strokeStyle='#aedbc9';
  c.beginPath();
  for (const [i,[at,y]] of record.preview.entries()) {
    const height=91-82*(y-min)/Math.max(.01,max-min);
    if (i) c.lineTo(x(at),height); else c.moveTo(x(at),height);
  }
  c.stroke();
  const tracks={fast:['#f2b26f',4],peaks:['#9cbbff',11],local:['#ff9bb5',18]};
  for (const [algorithm,report] of Object.entries(record.result)) {
    const [color,y]=tracks[algorithm];
    c.fillStyle=color;
    for (const point of report.decisions) c.fillRect(x(point.at_ns),y,2,7);
  }
  c.fillStyle='#f8e9b4';
  for (const mark of record.result.fast.pairs) c.fillRect(x(mark.at_ns),87,2,10);
  chart.hidden=false;
  return chart;
}
