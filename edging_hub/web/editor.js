export const outcomes = {full: 'Full orgasm', ruin: 'Ruin', denial: 'Denial'};
export const formats = {photo: 'Фото', gif: 'GIF', video: 'Видео'};
export const patterns = {steady:'Ровный', three:'Серия 3 / пауза 3', descending:'Серии 4 → 3 → 2',
  four:'Серия 4 / пауза 4',three_two:'Серия 3 / пауза 2',
  double:'Двойная скорость', triple:'Тройная скорость', relaxed:'Расслабляющие фрикции',
  acceleration:'Ускорение', tempo:'Отклонение темпа', random:'Случайный темп', teasing:'Дразнящий темп',
  cluster:'Короткие серии', red_green:'Красный и зелёный свет', red_light:'Красный свет',
  green_light:'Зелёный свет', custom:'Пользовательский рисунок'};
const rhythms = {three:patterns.three,four:patterns.four,three_two:patterns.three_two,
  descending:patterns.descending,random:patterns.random,
  cluster:patterns.cluster,red_green:patterns.red_green};
const speeds = {tempo:patterns.tempo,double:patterns.double,triple:patterns.triple,
  relaxed:patterns.relaxed,teasing:patterns.teasing,acceleration:patterns.acceleration};
let errorSequence=0;

export function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function field(title, control) {
  const label = el('label', undefined, 'field');
  control.setAttribute('aria-label',title);
  label.append(el('span', title), control);
  return label;
}
function input(type, value, change) {
  const node = el('input');
  node.type = type;
  node.value = value;
  node.oninput = () => change(node.value);
  return node;
}
function number(obj, key, title, min, max) {
  const node = input('number', obj[key], v => {
    if (node.validity.valid) obj[key] = Number(v);
    error.textContent=node.validity.valid?'':node.validationMessage;
  });
  Object.assign(node, {min, max, required:true});
  const label=field(title,node);
  const error=el('small','','range-error');
  error.id='field-error-'+(++errorSequence);
  node.setAttribute('aria-describedby',error.id);
  node.addEventListener('invalid',()=>{error.textContent=node.validationMessage;});
  label.append(error);
  return label;
}
function toggle(title, checked, change) {
  const node = el('input');
  node.type = 'checkbox';
  node.checked = checked;
  node.onchange = () => change(node.checked);
  const label = el('label', undefined, 'toggle');
  label.append(node, document.createTextNode(title));
  return label;
}
function choices(obj, key, labels, changed = () => {}) {
  const group = el('div', undefined, 'choices');
  for (const [value, title] of Object.entries(labels)) {
    group.append(toggle(title, obj[key].includes(value), checked => {
      obj[key] = obj[key].filter(v => v !== value);
      if (checked) obj[key].push(value);
      changed();
    }));
  }
  return group;
}
function select(obj, key, title, labels, changed) {
  const node = el('select');
  for (const [value, name] of Object.entries(labels)) node.add(new Option(name,value));
  node.value = obj[key];
  node.onchange = () => { obj[key] = node.value; changed(); };
  return field(title,node);
}

// Each end has a focusable thumb and a numeric input for values beyond the initial ruler.
export function range(obj, key, title, unit, min, initialMax, max, changed = () => {}, {minimumGap=0} = {}) {
  const row = el('div', undefined, 'range-row');
  const rail = el('div', undefined, 'rail');
  const fields = el('div', undefined, 'bounds');
  const sliders = [], numbers = [];
  const error = el('small', '', 'range-error');
  error.id='field-error-'+(++errorSequence);
  const orderMessage = minimumGap ? 'Нижняя граница должна быть меньше верхней' : 'Минимум больше максимума';
  function paint() {
    const pair = numbers.map(n => n.value === '' ? null : Number(n.value));
    const railMax = Math.min(max, Math.max(initialMax, ...pair));
    const invalid = pair[0] !== null && pair[1] !== null && pair[1] - pair[0] < minimumGap;
    numbers[0].setCustomValidity(invalid ? orderMessage : '');
    error.textContent = invalid ? orderMessage :
      numbers.find(n=>!n.validity.valid)?.validationMessage ?? '';
    sliders.forEach((slider, i) => {
      slider.max = railMax;
      slider.value = pair[i] ?? min;
      rail.style.setProperty(i ? '--hi' : '--lo', (slider.value-min)/(railMax-min)*100 + '%');
    });
    if (numbers.every(n => n.validity.valid)) {
      obj[key] = pair;
      changed();
    }
  }
  function fromSlider(i, value) {
    const other = numbers[1-i].valueAsNumber;
    numbers[i].value = Number.isFinite(other)
      ? (i ? Math.max(other + minimumGap, value) : Math.min(other - minimumGap, value))
      : value;
    paint();
  }
  for (const i of [0,1]) {
    const end = i ? 'максимум' : 'минимум';
    const n = input('number', obj[key][i], paint);
    Object.assign(n, {min, max, required:true});
    n.setAttribute('aria-label', title + ' ' + end);
    n.setAttribute('aria-describedby',error.id);
    const slider = input('range', obj[key][i], v => fromSlider(i, Number(v)));
    slider.min = min;
    slider.setAttribute('aria-label', title + ' ' + end);
    sliders.push(slider);
    numbers.push(n);
    rail.append(slider);
    if (i) fields.append(el('span','–'));
    fields.append(n);
  }
  rail.onpointerdown = event => {
    if (event.target !== rail || sliders[0].matches(':disabled')) return;
    const rect = rail.getBoundingClientRect();
    const fraction = Math.max(0,Math.min(1,(event.clientX-rect.left-8)/(rect.width-16)));
    const v = Math.round(min + fraction*(Number(sliders[0].max)-min));
    const [low,high] = obj[key];
    const i = Math.abs(v-low) < Math.abs(v-high) || (low === high && v < low) ? 0 : 1;
    fromSlider(i,v);
    sliders[i].focus();
  };
  fields.append(el('small',unit));
  row.append(el('span',title),rail,fields,error);
  paint();
  return row;
}
function section(title, open = false) {
  const node = el('details', undefined, 'section');
  node.open = open;
  node.append(el('summary',title));
  return node;
}

export function editor(form, d, sourcePicker) {
  const layout=el('div',undefined,'editor-layout');
  const nav=el('nav',undefined,'editor-nav');
  nav.setAttribute('aria-label','Разделы генератора');
  const area=el('div',undefined,'editor-panels');
  layout.append(nav,area);
  form.append(layout);
  const groups=[];
  function group(title, heading=title) {
    const panel=el('section',undefined,'editor-panel');
    panel.id='editor-section-'+groups.length;
    const control=el('button',title);
    control.type='button';
    control.setAttribute('aria-controls',panel.id);
    const entry={panel,control};
    groups.push(entry);
    control.onclick=()=>activate(entry);
    nav.append(control);
    panel.append(el('h2',heading));
    area.append(panel);
    return panel;
  }
  function activate(entry) {
    for (const item of groups) {
      item.panel.hidden=item!==entry;
      item.control.setAttribute('aria-current',String(item===entry));
    }
  }
  const base=group('Сессия и темп');
  const patternSection=group('Паттерны','Временные паттерны');
  const events=group('События и финал');
  const media=group('Медиа и источники');
  activate(groups[0]);
  const name = input('text',d.name,v => d.name = v);
  Object.assign(name,{required:true,maxLength:100});
  const description = el('textarea');
  description.rows = 2;
  description.maxLength = 500;
  description.value = d.description;
  description.oninput = () => d.description = description.value;
  base.append(field('Название',name),field('Краткое описание',description));
  const warmupTime=number(d,'warmup_seconds','Длительность разминки, с',1,86399);
  function showWarmup(enabled) {
    d.warmup_enabled=enabled;
    warmupTime.hidden=!enabled;
    warmupTime.querySelector('input').disabled=!enabled;
  }
  showWarmup(d.warmup_enabled);
  const durations=el('div');
  const stroking=d.stroking;
  const custom=el('div');
  function toggleCustom(enabled) {
    d.patterns=d.patterns.filter(key=>key!=='custom');
    if (enabled && stroking.custom.length) d.patterns.push('custom');
    showDurations();
  }
  const customToggle=toggle('Использовать свои рисунки',d.patterns.includes('custom'),toggleCustom);
  const customCheck=customToggle.querySelector('input');
  function drawCustom() {
    custom.replaceChildren(customToggle);
    customCheck.disabled=!stroking.custom.length;
    customCheck.checked=d.patterns.includes('custom');
    for (const [index,rhythm] of stroking.custom.entries()) {
      const row=el('fieldset');
      const name=input('text',rhythm.name,v=>rhythm.name=v);
      Object.assign(name,{required:true,maxLength:100});
      const beats=input('text',rhythm.beats,v=>rhythm.beats=v);
      Object.assign(beats,{required:true,maxLength:48,pattern:'[01]*1[01]*',title:'1 — удар, 0 — пауза'});
      const remove=el('button','Удалить рисунок '+(index+1));
      remove.type='button';
      remove.onclick=()=>{
        stroking.custom.splice(index,1);
        if (!stroking.custom.length) toggleCustom(false);
        drawCustom();
      };
      row.append(field('Название рисунка '+(index+1),name),
        field('Удары рисунка '+(index+1)+' (1 — удар, 0 — пауза)',beats),remove);
      custom.append(row);
    }
    const add=el('button','Добавить рисунок');
    add.type='button';
    add.disabled=stroking.custom.length>=20;
    add.onclick=()=>{
      stroking.custom.push({name:'Рисунок '+(stroking.custom.length+1),beats:'1011'});
      toggleCustom(true);
      drawCustom();
    };
    custom.append(add);
  }
  function showDurations() {
    durations.replaceChildren();
    for (const [key,label] of Object.entries({...rhythms,...speeds,custom:patterns.custom})) {
      if (!d.patterns.includes(key)) continue;
      const weights={value:stroking.weights[key] ?? 100};
      const weight=input('range',weights.value,v=>{
        stroking.weights[key]=Number(v);
        value.textContent=v;
      });
      Object.assign(weight,{min:0,max:100});
      const value=el('output',String(weights.value));
      const labelControl=field('Вес · '+label,weight);
      labelControl.classList.add('weight');
      labelControl.append(value);
      durations.append(labelControl);
      if (key==='cluster' || key==='red_green') continue;
      if (!d.pattern_seconds[key]) d.pattern_seconds[key]=[6,12];
      durations.append(range(d.pattern_seconds,key,'Длительность · '+label,'с',1,60,86400));
    }
    if (d.patterns.includes('tempo')) durations.append(number(stroking,'tempo_deviation','Отклонение темпа, %',0,100));
    if (d.patterns.includes('cluster')) durations.append(
      range(stroking,'cluster_sets','Подходы коротких серий','шт.',1,10,10),
      range(stroking,'cluster_reps','Удары в серии','шт.',1,60,60));
    if (d.patterns.includes('red_green')) durations.append(
      range(stroking,'light_cycles','Циклы красного и зелёного света','шт.',1,10,10),
      range(stroking,'green_seconds','Зелёный свет','с',1,60,60),
      range(stroking,'red_seconds','Красный свет','с',1,60,60));
  }
  showDurations();
  drawCustom();
  base.append(range(d,'duration','Длительность','мин',1,60,1440),
    toggle('Разминка', d.warmup_enabled, showWarmup),warmupTime,
    toggle('Скрывать счётчики E/R/O в игре',d.hide_event_counts,on=>{d.hide_event_counts=on;}),
    range(d,'standard_bpm','Базовый темп','BPM',1,160,480),
    range(d,'interval','Интервал до розыгрыша','с',1,60,86400),
    number(d,'tempo_percent','Предел от максимального BPM, %',1,100));
  patternSection.append(choices(d,'patterns',rhythms,showDurations),
    choices(d,'patterns',speeds,showDurations),custom,durations);

  const final = section('Финал');
  const weights = el('div');
  function eligible(k) {
    return k === 'denial' ? d.denial_enabled : d[k].enabled && d[k].count[1] > 0;
  }
  function distribute(keys,total) {
    const sum = keys.reduce((s,k) => s+d.final[k],0);
    let remainder = total, cumulative = 0;
    keys.forEach((k,i) => {
      cumulative += sum ? total*d.final[k]/sum : total/keys.length;
      const share = i === keys.length-1 ? remainder : Math.round(cumulative)-(total-remainder);
      d.final[k] = share;
      remainder -= share;
    });
  }
  function renderWeights() {
    const keys = Object.keys(outcomes).filter(eligible);
    for (const k of Object.keys(outcomes)) if (!eligible(k)) d.final[k] = 0;
    distribute(keys,100);
    weights.replaceChildren();
    if (!keys.length) weights.append(el('p','Включите хотя бы один исход для финала.','range-error'));
    const controls = [];
    for (const k of keys) {
      const slider = input('range',d.final[k],v => {
        d.final[k] = Number(v);
        distribute(keys.filter(other => other !== k),100-d.final[k]);
        for (const [key,s,o] of controls) { s.value=d.final[key]; o.textContent=d.final[key]+'%'; }
      });
      Object.assign(slider,{min:0,max:100,disabled:keys.length===1});
      const out = el('output',d.final[k]+'%');
      controls.push([k,slider,out]);
      const label = field(outcomes[k],slider);
      label.classList.add('weight');
      label.append(out);
      weights.append(label);
    }
  }
  for (const [k,title] of Object.entries({edge:'Edge',ruin:'Ruin',full:'Full orgasm'})) {
    const event = d[k], block = section(title,k==='edge'), group = el('fieldset');
    group.disabled = !event.enabled;
    block.append(toggle('Включить '+title,event.enabled,on => {
      event.enabled=on; group.disabled=!on; renderWeights();
    }),group);
    group.append(range(event,'count','Количество '+title,'раз',0,10,999,renderWeights));
    if (k === 'edge') group.append(range(event,'countdown','Отсчёт перед Edge','с',0,60,86400),
      toggle('Автоподтверждение через 10 с',event.auto_confirm,on => { event.auto_confirm=on; }),
      range(event,'phase','Длительность Edge','с',0,60,86400));
    group.append(range(event,'rest','Отдых после '+title,'с',0,180,86400),
      range(event,'gap','Интервал между '+title,'с',0,300,86400));
    events.append(block);
  }
  const lube=section('Lube');
  const lubeFields=el('fieldset');
  lubeFields.disabled=!stroking.lube.enabled;
  lube.append(toggle('Включить Lube',stroking.lube.enabled,on=>{
    stroking.lube.enabled=on;
    lubeFields.disabled=!on;
  }),lubeFields);
  lubeFields.append(number(stroking.lube,'weight','Вес Lube',0,100),
    number(stroking.lube,'gap','Минимальный интервал Lube, с',1,86400),
    el('small','Вес влияет на выбор Lube среди доступных ключевых событий. Интервал начинается после «Нанес».'));
  events.append(lube);
  final.append(toggle('Разрешить Denial',d.denial_enabled,on => {d.denial_enabled=on; renderWeights();}),weights);
  renderWeights();
  events.append(final);

  const penalty = section('Пенальти за превышение лимита O');
  const options = el('fieldset');
  const penaltyMode = () => options.hidden = options.disabled = d.penalty.mode !== 'continue';
  penalty.append(select(d.penalty,'mode','При превышении лимита',{stop:'Game over',continue:'Продолжить сессию'},penaltyMode),options);
  options.append(number(d.penalty,'seconds','Предел времени, с',0,86400),
    range(d.penalty,'patterns','Дополнительные паттерны','шт.',0,10,999),
    number(d.penalty,'probability','Вероятность бонусного события, %',0,100),
    choices(d.penalty,'bonus',{edge:'Edge',ruin:'Ruin',full:'Full orgasm'}));
  penaltyMode();
  events.append(penalty);

  const m = d.media;
  const gif = number(m,'gif_seconds','Фиксированный показ GIF, с',1,86400);
  const gifMinimum = number(m,'gif_min_seconds','Минимальный показ GIF, с',1,86400);
  const video = number(m,'video_seconds','Показ видео, с',1,86400);
  function modes() {
    gif.hidden = gif.querySelector('input').disabled = m.gif_mode !== 'fixed';
    gifMinimum.hidden = gifMinimum.querySelector('input').disabled = m.gif_mode !== 'auto';
    video.hidden = video.querySelector('input').disabled = m.video_mode !== 'limited';
  }
  media.append(sourcePicker, el('h3','Форматы медиа'),
    choices(m,'formats',formats),number(m,'photo_seconds','Показ фото, с',1,86400),
    select(m,'gif_mode','Показ GIF',{auto:'По длине цикла с минимумом',fixed:'Фиксированное время'},modes),gifMinimum,gif,
    select(m,'video_mode','Показ видео',{full:'До конца',limited:'Ограничить время'},modes),video,
    number(m,'video_limit','Максимальная длина исходного видео, с',1,86400));
  modes();
  // Hidden panels still contain saved fields. Reveal the first invalid field before focusing it.
  return ()=>{
    const invalid=[...form.elements].find(field=>field.willValidate && !field.validity.valid);
    if (!invalid) return true;
    const entry=groups.find(group=>group.panel.contains(invalid));
    if (entry) activate(entry);
    for (let parent=invalid.parentElement; parent && parent!==form; parent=parent.parentElement) {
      if (parent instanceof HTMLDetailsElement) parent.open=true;
    }
    invalid.focus();
    invalid.reportValidity();
    return false;
  };
}
