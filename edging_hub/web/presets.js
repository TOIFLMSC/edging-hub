import {openGame, sessionReport} from './game.js';
import {editor, el, formats} from './editor.js';
import {telegramPicker, readNotice} from './telegram-picker.js';
import {telegramSettings} from './telegram-account.js';
import {handyPanel} from './handy.js';
import {civetJournal} from './civet-journal.js';
import {civetDevice} from './civet-device.js';
import {accountPage, showGateStatus, showSignIn, usersPage} from './account.js';

const gate = document.querySelector('#account-gate');
const shell = document.querySelector('.shell');
const main = document.querySelector('#main');
const accountNav = document.querySelector('[data-route="account"]');
const usersNav = document.querySelector('[data-route="users"]');
const status = document.querySelector('#status');
const repostSuccess = {node:document.querySelector('[data-repost-success]')};
const repostError = {node:document.querySelector('[data-repost-error]')};
let settings, closeGame, transition=0, backMessage='';
let selectedId, profile, authLookup=0;
const authEvents=typeof BroadcastChannel==='undefined' ? null : new BroadcastChannel('edging-hub-auth');
const serializeAuth=action=>navigator.locks ? navigator.locks.request('edging-hub-auth',action) : action();
const expiredNotice='Сеанс завершён. Войдите снова.';
const span = pair => pair[0] === pair[1] ? String(pair[0]) : pair.join('–');

async function request(path, method='GET', data, revision, signal, username, permit) {
  const headers = {};
  if (permit && (path==='browser/start' || path==='browser/sync')) headers['X-Diagnostic-Lab']=permit;
  if (data) headers['Content-Type']='application/json';
  if (revision) headers['If-Match']=String(revision);
  if (username) headers['X-Edging-Hub-Account']=username;
  const keepalive = path==='settings/audio' && method==='PUT';
  const response = await fetch('/api/'+path,{method,headers,body:data && JSON.stringify(data),cache:'no-store',signal,keepalive});
  const result = await response.json().catch(()=>({}));
  if (!response.ok) {
    const detail = result.detail;
    const message = Array.isArray(detail) ? detail.map(e => {
      const key = e.loc.slice(1).join('.');
      return (key ? key+' · ' : '') + e.msg.replace(/^Value error, /,'');
    }).join('\n') : detail;
    const error = new Error(message || 'Не удалось выполнить запрос');
    error.status = response.status;
    error.retryAfter = Number(response.headers.get('Retry-After')) || 0;
    throw error;
  }
  return result;
}
function clearProfile(resetRoute = true) {
  shell.hidden=true;
  closeGame?.();
  closeGame=null;
  civetDevice.setAccount(null);
  transition++;
  profile?.controller.abort();
  profile=null;
  settings=selectedId=undefined;
  backMessage='';
  main.replaceChildren();
  for (const dialog of document.querySelectorAll('body > .telegram-login')) {
    dialog.close();
    dialog.remove();
  }
  gate.querySelector('form')?.reset();
  gate.replaceChildren();
  for (const notice of [repostSuccess,repostError]) {
    clearTimeout(notice.timer);
    notice.node.textContent='';
    notice.node.hidden=true;
  }
  status.textContent=status.className='';
  document.body.classList.remove('on-stage');
  if (resetRoute) history.replaceState(null,'',location.pathname+location.search);
}

function loginPage(setupRequired, notice) {
  showSignIn(gate,{setupRequired, notice, api:(...args)=>serializeAuth(()=>request(...args)), onSignIn(account) {
    openProfile(account);
    authEvents?.postMessage('session');
  }});
}

async function profileRequest(session,path,method,data,revision,signal,permit) {
  const ownSignal=session.controller.signal;
  ownSignal.throwIfAborted();
  try {
    const requestSignal=signal ? AbortSignal.any([signal,ownSignal]) : ownSignal;
    const send=()=>{
      requestSignal.throwIfAborted();
      return request(path,method,data,revision,requestSignal,session.account?.username,permit);
    };
    const result=await (path==='auth/password' ? serializeAuth(send) : send());
    ownSignal.throwIfAborted();
    return result;
  } catch(error) {
    ownSignal.throwIfAborted();
    if (session.account && error.status===401) {
      if (path==='auth/password') {
        await checkSession(session);
      } else {
        boot({notice:expiredNotice});
      }
      ownSignal.throwIfAborted();
    }
    throw error;
  }
}

function openProfile(account, keepRoute = false) {
  clearProfile(!keepRoute);
  const controller=new AbortController();
  const key=account ? crypto.getRandomValues(new Uint32Array(4)).join('.') : 'local';
  const session={account,controller,key,api:(...args)=>profileRequest(session,...args)};
  profile=session;
  civetDevice.setAccount(account?.admin ? account : null);
  if (civetDevice.remembered) {
    session.restore=session.api('devices').then(({civet})=>{
      if (profile!==session || civetDevice.state!=='disconnected') return;
      if (!civet?.saved) civetDevice.forget();
      else if (civet.enabled) return civetDevice.restore();
    }).catch(()=>false);
  }
  accountNav.hidden=!account;
  usersNav.hidden=!account?.admin;
  gate.hidden=true;
  shell.hidden=false;
  return navigate(routeFromLocation(),{replace:true});
}

async function boot({initial = false, notice = ''} = {}) {
  const lookup=++authLookup;
  clearProfile(!initial);
  showGateStatus(gate,'Edging Hub','Проверяем вход…');
  try {
    const {account,setup_required,local}=await request('auth/me').catch(async error=>{
      if (!initial || error.status!==404 || (await request('health')).account_mode!=='local') throw error;
      return {local:true};
    });
    if (lookup!==authLookup) return;
    if (local || account) {
      await openProfile(account,initial);
    } else if (account===null) {
      clearProfile();
      loginPage(setup_required,notice);
    } else {
      throw Error('Не удалось проверить вход');
    }
  } catch {
    if (lookup===authLookup) showGateStatus(gate,'Вход в Edging Hub','Не удалось проверить вход.',()=>boot({initial,notice}));
  }
}

function logout(username=profile?.account?.username) {
  return serializeAuth(()=>logoutNow(username));
}

async function logoutNow(username) {
  const lookup=++authLookup;
  clearProfile();
  showGateStatus(gate,'Выход','Завершаем сеанс…');
  try {
    await request('auth/logout','POST',{},undefined,undefined,username);
    authEvents?.postMessage('session');
    if (lookup===authLookup) loginPage(false);
  } catch (error) {
    if (lookup!==authLookup) return;
    if (error.status===401) return boot({notice:expiredNotice});
    showGateStatus(gate,'Выход','Не удалось выйти из аккаунта.',()=>logout(username));
  }
}

async function checkSession(session) {
  if (!session?.account || profile!==session) return;
  if (session.checking) return session.checking;
  session.checking=(async ()=>{
    const {account,setup_required}=await request('auth/me',undefined,undefined,undefined,session.controller.signal);
    if (profile!==session) return;
    if (account?.username===session.account.username) {
      shell.hidden=false;
    } else if (account) {
      await openProfile(account);
    } else {
      clearProfile();
      loginPage(setup_required,expiredNotice);
    }
  })().catch(()=>{
    if (profile===session && shell.hidden) {
      clearProfile(false);
      showGateStatus(gate,'Вход в Edging Hub','Не удалось проверить вход.',()=>boot());
    }
  }).finally(()=>{session.checking=null;});
  return session.checking;
}

function button(title, action, primary=false) {
  const node = el('button',title,primary?'primary':'');
  node.type='button';
  node.onclick=()=> Promise.resolve().then(action).catch(report);
  return node;
}
function report(err) {
  if (!profile || err.name==='AbortError') return;
  status.textContent = err.message;
  status.className = 'error';
}
function notifyRepost(message,failed=false) {
  const notice=failed ? repostError : repostSuccess;
  clearTimeout(notice.timer);
  notice.node.textContent=message;
  notice.node.hidden=false;
  notice.timer=setTimeout(()=>{notice.node.hidden=true;},failed?5000:3000);
}
function page(title, route='library') {
  main.replaceChildren();
  status.textContent='';
  status.className='';
  document.title=title+' · Edging Hub';
  document.body.classList.toggle('on-stage',route==='ready');
  document.querySelectorAll('[data-route]').forEach(n => n.setAttribute('aria-current',String(n.dataset.route===route)));
  window.scrollTo(0,0);
}

const views=new Set(['library','launch','editor','ready','history','result','settings','account','users','diagnostic']);
function routeFromLocation() {
  const [view,id]=location.hash.slice(1).split('/');
  return views.has(view) ? {view,id} : {view:'library'};
}
function routeHash({view,id}) {
  return view==='library' ? '' : '#'+view+(id?'/'+id:'');
}
function navigate(route,{replace=false,message='',result}={}) {
  if (!profile) return;
  const key=profile.key;
  const hash=routeHash(route);
  const focus=document.activeElement?.dataset.returnFocus;
  const previous=history.state?.profile===key ? history.state : {};
  const from=location.hash;
  const address=location.pathname+location.search+hash;
  if (replace || hash===from) history.replaceState({...previous,profile:key,route},'',address);
  else {
    history.replaceState({...previous,profile:key,route:routeFromLocation(),focus},'');
    history.pushState({profile:key,route,from},'',address);
  }
  return renderRoute(route,{message,result});
}
function backTo(route,message='') {
  if (routeHash(route)===history.state?.from) {
    backMessage=message;
    history.back();
  } else return navigate(route,{replace:true,message});
}
function markFocus(button,key) {
  button.dataset.returnFocus=key;
  return button;
}
function focusView(key) {
  const previous=key && [...document.querySelectorAll('[data-return-focus]')].find(node=>node.dataset.returnFocus===key);
  const target=previous || main.querySelector('h1');
  if (!target) return;
  if (!previous) target.tabIndex=-1;
  target.focus({preventScroll:!previous});
}
function heading(title, action) {
  const h=el('header');
  h.append(el('h1',title));
  if (action) h.append(action);
  main.append(h);
}
function actions(...buttons) {
  const bar=el('div',undefined,'actions');
  bar.append(...buttons);
  return bar;
}
function chips(values) {
  const list=el('div',undefined,'chips');
  values.forEach(v=>list.append(el('span',v)));
  return list;
}
function library(items,active,message='') {
  const {api}=profile;
  page('Генераторы');
  const create = markFocus(button('Создать генератор',()=>navigate({view:'editor',id:'new'}),true),'create');
  heading('Генераторы',items.length ? create : null);
  if (active.diagnostics && profile.account?.admin) {
    main.append(actions(button('Диагностика Stage',()=>navigate({view:'diagnostic'}))));
  }
  const running=items.find(item=>item.id===active.preset);
  if (running) {
    const finish=button('Завершить сессию',async()=>{
      if (!window.confirm('Завершить сессию «'+running.name+'»? Она останется в журнале.')) return;
      finish.disabled=true;
      try {
        await api('live/'+active.id+'/finish','POST',{});
        if (finish.isConnected) await navigate({view:'library'},{message:'Сессия завершена'});
      } catch(error) {
        if (error.status!==409) throw error;
        if (finish.isConnected) await navigate({view:'library'},{message:error.message});
      } finally {
        finish.disabled=false;
      }
    });
    main.append(actions(markFocus(button('Вернуться к сессии · '+running.name,()=>navigate({view:'ready',id:running.id})),
      'resume:'+running.id),finish));
  }
  if (!items.length) {
    const empty=el('section',undefined,'empty');
    empty.append(el('h2','Первый генератор'),el('p','Сохраните длительность, ритм и правила своей сессии.'),create);
    main.append(empty);
  }
  for (const item of items) {
    const card=el('article',undefined,'card');
    card.append(el('h2',item.name));
    if (item.description) card.append(el('p',item.description));
    card.append(chips([span(item.duration)+' мин',...Object.keys(formats).filter(k=>item.media.formats.includes(k)).map(k=>formats[k])]),
      actions(markFocus(button('Запустить',()=>navigate({view:'launch',id:item.id}),true),'launch:'+item.id),
        markFocus(button('Редактировать',()=>navigate({view:'editor',id:item.id})),'edit:'+item.id)));
    main.append(card);
  }
  status.textContent=message;
}
function edit(saved) {
  const {api}=profile;
  page('Редактор генератора','editor');
  const {id,revision,...draft}=structuredClone(saved);
  selectedId=id;
  const form=el('form');
  form.id='editor';
  form.noValidate=true;
  const save=el('button','Сохранить','primary');
  save.type='submit';
  save.setAttribute('form','editor');
  heading(id ? saved.name : 'Новый генератор', save);
  const validate=editor(form,draft,telegramPicker(draft.media,api));
  const error=el('p','','range-error');
  error.setAttribute('role','alert');
  form.append(error,actions(button('К генераторам',()=>backTo({view:'library'}))));
  form.onsubmit=async e=>{
    e.preventDefault();
    if (!validate()) return;
    const submittingFrom=location.hash;
    save.disabled=true;
    try {
      const stored=await api(id ? 'presets/'+id : 'presets', id ? 'PUT' : 'POST',draft,revision);
      selectedId=stored.id;
      if (form.isConnected && location.hash===submittingFrom) await backTo({view:'library'},'Генератор сохранён');
    } catch(err) {
      if (form.isConnected && location.hash===submittingFrom) {
        error.textContent=err.message;
        if (err.status===409) error.append(' ',button('Открыть актуальную версию',()=>navigate({view:'editor',id},{replace:true})));
        error.scrollIntoView({block:'center'});
      }
    } finally {save.disabled=false;}
  };
  main.append(form);
}
async function durationEstimate(api, item, handy = false) {
  try {
    const estimate=await api('presets/'+item.id+'/duration-estimate'+(handy ? '?handy=true' : ''));
    const low=Math.max(1,Math.floor(estimate.low_seconds/60));
    if (estimate.high_seconds===null) return 'от '+low+' мин';
    const high=Math.max(low+1,Math.ceil(estimate.high_seconds/60));
    return `${low}–${high} мин`;
  } catch {
    return 'Оценка недоступна';
  }
}

function preview(item) {
  const {api}=profile;
  selectedId=item.id;
  page('Карточка запуска');
  const card=el('article',undefined,'preview');
  card.append(button('К генераторам',()=>backTo({view:'library'})),el('h1',item.name));
  if (item.description) card.append(el('p',item.description));
  const list=el('dl');
  const forecast=durationEstimate(api,item);
  const estimate=el('div',undefined,'launch-forecast');
  const minutes=el('strong','Считаем…');
  minutes.dataset.durationEstimate='';
  forecast.then(text=>{minutes.textContent=text;});
  estimate.append(el('small','Примерная длительность'),minutes);
  const launch=markFocus(button('Перейти в игру',()=>navigate({view:'ready',id:item.id}),true),'play:'+item.id);
  const start=el('div',undefined,'launch-start');
  start.append(estimate,launch);
  if (civetDevice.state==='connected') {
    const label=el('label',undefined,'toggle');
    const sensor=Object.assign(el('input'),{type:'checkbox',checked:true});
    label.append(sensor,'Использовать Civet');
    start.append(label);
    launch.addEventListener('click',()=>{
      if(profile)profile.civetChoice={preset:item.id,selected:sensor.checked};
    });
  }
  if (item.media.sources.length) {
    const notice=el('p',readNotice,'source-notice');
    notice.id='launch-read-notice';
    launch.setAttribute('aria-describedby',notice.id);
    start.append(notice);
  }
  card.append(start);
  const tempoCap=Math.max(1,Math.floor(settings.max_bpm*item.tempo_percent/100));
  const info={
    'Разминка':item.warmup_enabled ? item.warmup_seconds+' с · входит в длительность' : 'Выключена',
    'Интервал до розыгрыша':span(item.interval)+' с',
    'Базовый темп':span(item.standard_bpm.map(bpm=>Math.min(tempoCap,bpm)))+' BPM',
    'Потолок темпа':tempoCap+' BPM',
    'Медиа':'Источники не выбраны'
  };
  const mediaStatus = el('dd', info['Медиа']);
  for (const [key,value] of Object.entries(info)) {
    const field=key==='Медиа' ? mediaStatus : el('dd',value);
    list.append(el('dt',key),field);
  }
  card.append(list);
  if (item.media.sources.length) {
    mediaStatus.textContent = 'Проверяем подключение…';
    api('telegram/status').then(status => {
      if (status.state !== 'connected') {
        mediaStatus.textContent = 'Telegram не подключён';
        return;
      }
      const selected = item.media.sources.filter(id => id.startsWith('tg:' + status.account + ':'));
      if (!selected.length) {
        mediaStatus.textContent = 'Выберите источники для этого аккаунта';
        return;
      }
      if (!item.media.formats.length) {
        mediaStatus.textContent = 'Форматы медиа отключены';
        return;
      }
      const prepare = async () => {
        if (!card.isConnected) return;
        try {
          const {ready,planned,message}=await api('telegram/prepare/'+item.id,'POST',{});
          mediaStatus.textContent = [ready?'Готовых вложений: '+ready:'Подготавливаем медиа…',
            planned?'постов и альбомов в очереди: '+planned:'',message].filter(Boolean).join(' · ');
          if (card.isConnected) setTimeout(prepare,1000);
        } catch(error) {mediaStatus.textContent=error.message;}
      };
      prepare();
    }).catch(() => { mediaStatus.textContent = 'Не удалось проверить подключение Telegram'; });
  }
  card.append(actions(markFocus(button('Редактировать',()=>navigate({view:'editor',id:item.id})),'edit:'+item.id)));
  main.append(card);
}
function ready(item) {
  const session=profile;
  const {api}=session;
  const instance=transition;
  const useCivet=session.civetChoice?.preset===item.id ? session.civetChoice.selected : civetDevice.state==='connected';
  session.civetChoice=null;
  page('Перед стартом','ready');
  closeGame=openGame(main,item,api,()=>backTo({view:'launch',id:item.id}),async id=>{
    const result=await api('history/'+id);
    if (transition===instance && location.hash===routeHash({view:'ready',id:item.id})) {
      await navigate({view:'result',id},{replace:true,result});
    }
  },(message,failed)=>{
    if (profile===session) notifyRepost(message,failed);
  },handy=>durationEstimate(api,item,handy),session.account && {
    username:session.account.username,check:()=>checkSession(session),useCivet
  });
}
function historyPage(games) {
  const {api}=profile;
  page('Журнал','history');
  heading('Журнал');
  if (!games.length) main.append(el('p','Завершённых сессий пока нет.','empty'));
  for (const game of games) {
    const card=el('article',undefined,'card');
    const seconds=Math.floor(game.elapsed);
    card.append(el('h2',game.preset+(game.civet_mode==='service'?' · Сервисная сессия':'')),
      el('p',Math.floor(seconds/60)+' мин '+seconds%60+' с'),
      markFocus(button('Открыть сессию',()=>navigate({view:'result',id:game.id})),'result:'+game.id));
    main.append(card);
  }
  const recordings=el('div');
  main.append(recordings);
  api('civet/recordings').then(incomplete=>{
    for (const item of incomplete) {
      if (!games.some(game=>game.id===item.game_id)) recordings.append(civetJournal(item.game_id,api,{incomplete:true}));
    }
  }).catch(err=>{
    if (err.status!==404) recordings.append(el('p','Не удалось загрузить отдельные записи Civet.'));
  });
}
function settingsPage() {
  const {api}=profile;
  page('Настройки','settings');
  heading('Настройки');
  const form=el('form',undefined,'card');
  const label=el('label',undefined,'field');
  const bpm=el('input');
  Object.assign(bpm,{type:'number',min:1,max:480,required:true,value:settings.max_bpm});
  const handyHint=el('small');
  handyHint.hidden=true;
  label.append(el('span','Глобальный максимум BPM'),bpm,handyHint);
  const cacheLabel=el('label',undefined,'field');
  const cache=el('input');
  Object.assign(cache,{type:'number',min:16,max:16384,required:true,value:settings.media_cache_mib});
  cacheLabel.append(el('span','Кэш медиа Telegram, МиБ'),cache);
  const fileLimitLabel=el('label',undefined,'field');
  const fileLimit=el('input');
  Object.assign(fileLimit,{type:'number',min:1,max:16384,required:true,value:settings.media_file_limit_mib});
  fileLimitLabel.append(el('span','Максимальный размер файла Telegram, МиБ'),fileLimit);
  const repost={target:settings.telegram_repost};
  let savedTarget=repost.target, savedBpm=settings.max_bpm, savedCache=settings.media_cache_mib;
  let savedFileLimit=settings.media_file_limit_mib;
  const save=el('button','Сохранить','primary');
  form.append(label,cacheLabel,fileLimitLabel,telegramPicker(null,api,repost),save);
  form.onsubmit=async e=>{
    e.preventDefault();
    save.disabled=true;
    try {
      const nextBpm=Number(bpm.value), nextCache=Number(cache.value), nextFileLimit=Number(fileLimit.value);
      const values={};
      if (nextBpm!==savedBpm) values.max_bpm=nextBpm;
      if (nextCache!==savedCache) values.media_cache_mib=nextCache;
      if (nextFileLimit!==savedFileLimit) values.media_file_limit_mib=nextFileLimit;
      const target=repost.target;
      if (target!==savedTarget) values.telegram_repost=target;
      settings=await api('settings','PUT',values);
      savedTarget=settings.telegram_repost;
      savedBpm=settings.max_bpm;
      savedCache=settings.media_cache_mib;
      savedFileLimit=settings.media_file_limit_mib;
      if (repost.target===target) repost.setTarget(savedTarget);
      if (Number(bpm.value)===nextBpm) bpm.value=savedBpm;
      if (Number(cache.value)===nextCache) cache.value=savedCache;
      if (Number(fileLimit.value)===nextFileLimit) fileLimit.value=savedFileLimit;
      status.textContent='Настройки сохранены';
    } catch(err) {report(err);} finally {save.disabled=false;}
  };
  let handyLimit;
  function validateBpm() {
    const next=Number(bpm.value);
    bpm.setCustomValidity(handyLimit && next!==savedBpm && next>handyLimit
      ? `Потолок подключённого Handy — ${handyLimit} BPM` : '');
  }
  bpm.addEventListener('input',validateBpm);
  if (profile.account) {
    const devices=el('section',undefined,'card');
    devices.append(el('h2','Устройства'),
      button('Открыть устройства',()=>navigate({view:'account'})));
    main.append(form,devices,telegramSettings(api));
    return;
  }
  const handy=handyPanel(api,{onLimit(limit) {
    handyLimit=limit;
    handyHint.hidden=!limit;
    handyHint.textContent=limit ? `С Handy применяется предел ${limit} BPM` : '';
    validateBpm();
  }});
  handy.form.classList.add('card');
  main.append(form,handy.form,telegramSettings(api));
  handy.load();
}
async function loadView({view,id},message,result) {
  const {api,account}=profile;
  if (['account','launch','ready','diagnostic'].includes(view)) await profile.restore;
  if (view==='diagnostic') {
    if (!account?.admin) return null;
    const session=profile;
    const status=await api('diagnostic');
    const {openLab}=await import('./diagnostic_lab.js');
    return ()=>{
      page('Диагностика Stage','diagnostic');
      closeGame=openLab(main,status,api,{username:account.username,check:()=>checkSession(session)},
        ()=>navigate({view:'library'},{replace:true}),()=>navigate({view:'diagnostic'},{replace:true}));
    };
  }
  if (view==='account') {
    if (!account) return null;
    return ()=>{
      page('Мой аккаунт','account');
      closeGame=accountPage(main,account,api,heading,logout);
    };
  }
  if (view==='users') {
    if (!account?.admin) return null;
    const accounts=await api('auth/users');
    return ()=>{
      page('Пользователи','users');
      usersPage(main,accounts,api,heading);
    };
  }
  if (view==='library') {
    const [items,active]=await Promise.all([api('presets'),api('live')]);
    return ()=>library(items,active,message);
  }
  if (view==='settings') {
    const saved=await api('settings');
    return ()=>{settings=saved; settingsPage();};
  }
  if (view==='history') {
    const games=await api('history');
    return ()=>historyPage(games);
  }
  if (view==='result') {
    const snapshot=result ?? await api('history/'+id);
    return ()=>{
      const fromHistory=history.state?.from==='#history';
      page('Итог',fromHistory?'history':'library');
      main.append(sessionReport(snapshot,()=>backTo({view:fromHistory?'history':'library'}),
        fromHistory?'К журналу':'К генераторам'),civetJournal(id,api));
    };
  }
  if (view==='editor' && id==='new') {
    const defaults=await api('defaults');
    return ()=>edit(defaults);
  }
  const [items,config]=await Promise.all([api('presets'),view==='launch' && api('settings')]);
  const item=items.find(item=>item.id===id) ?? (view==='editor' && !id ? items[0] : null);
  if (!item) {
    if (view==='editor' && !id) {
      const defaults=await api('defaults');
      return ()=>edit(defaults);
    }
    return null;
  }
  if (view==='editor') return ()=>edit(item);
  if (view==='ready') return ()=>ready(item);
  return ()=>{settings=config; preview(item);};
}

async function renderRoute(route,{message='',focus,result}={}) {
  if (!profile) return;
  const request=++transition;
  closeGame?.();
  closeGame=null;
  try {
    const view=await loadView(route,message,result);
    if (request!==transition) return;
    if (!view) return navigate({view:'library'},{replace:true,message:'Генератор не найден'});
    view();
    focusView(focus);
  } catch(error) {
    if (request===transition) report(error);
  }
}

document.querySelectorAll('[data-route]').forEach(node=>{
  const view=node.dataset.route;
  markFocus(node,'nav:'+view);
  node.onclick=()=>{
    if (view==='editor' && routeFromLocation().view==='editor') return;
    navigate({view,id:view==='editor'?selectedId:undefined});
  };
});
window.addEventListener('popstate',event=>{
  const message=backMessage;
  backMessage='';
  if (!profile) {
    history.replaceState(null,'',location.pathname+location.search);
  } else if (event.state?.profile && event.state.profile!==profile.key) {
    navigate({view:'library'},{replace:true});
  } else if (!event.state?.profile) {
    navigate(routeFromLocation(),{replace:true,message});
  } else {
    renderRoute(routeFromLocation(),{focus:event.state?.focus,message});
  }
});
authEvents?.addEventListener('message',event=>{
  if (event.data==='session' && profile?.key!=='local') boot();
});
document.addEventListener('visibilitychange',()=>{
  if (document.visibilityState==='visible') checkSession(profile);
});
window.addEventListener('pagehide',()=>{
  if (!profile?.account) return;
  shell.hidden=true;
  document.querySelectorAll('dialog[open]').forEach(dialog=>dialog.close());
});
window.addEventListener('pageshow',event=>{
  if (!event.persisted) return;
  if (profile?.account) checkSession(profile);
  else if (!profile) boot();
});
boot({initial:true});
