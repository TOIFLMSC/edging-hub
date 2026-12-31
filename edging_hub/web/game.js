import {el, outcomes, patterns} from './editor.js';
import {TelegramPlayer} from './media.js';
import {GifPlayer} from './gif-player.js';
import {BrowserMetronome, ServerClock} from './browser-metronome.js';
import {handyPanel} from './handy.js';
import {civetMotion,civetPanel} from './civet.js';
import {civetDevice} from './civet-device.js';
import {civetMarkers} from './civet-calibration.js';
import {gameMotion} from './game-motion.js';
import {browserSession} from './browser-session.js';

const phases = {warmup:'Вступление',play:'Игра', countdown:'Подготовка', edge_ready:'Ожидание подтверждения',
  edge_hold:'Edge', rest:'Отдых',
  paused:'Пауза', question:'Решение', final:'Финал',
  full_active:'Full', full_cooldown:'Замедление', ruin_active:'Ruin', lube:'Lube',
  ruin_manual:'Обработка Ruin', ruin_final_rest:'Завершение', ruin_recovery:'Возвращение к темпу', finished:'Итог'};
const events = {...outcomes, edge:'Edge', lube:'Lube'};
const taskStages = {countdown:'Подготовка',edge_ready:'Ожидание подтверждения',edge_hold:'Удержание',
  full_cooldown:'Замедление',final:'Финал',
  ruin_active:'Ожидание отметки Ruin',ruin_manual:'Подтверждение отметки',ruin_final_rest:'Перед итогом'};
const reasons = {completed:'Штатный финал', penalty:'Game over · пенальти', player_stopped:'Game over · выбор игрока',
  access_revoked:'Доступ к аккаунту отключён'};
const entries = {started:'Старт',warmup:'Вступление',pattern:'Паттерн',tempo:'Смена темпа',interval:'Интервал',
  standard_started:'Стандартный блок',temporary_started:'Временный паттерн',
  rest:'Отдых',rest_ended:'Конец отдыха',credited:'Зачтено',early_o:'Ранний O без зачёта',
  countdown:'Отсчёт',edge_ready:'Ожидание подтверждения',edge_timer_disabled:'Автоподтверждение отключено',
  edge_timer_enabled:'Автоподтверждение включено',
  outcome_ready:'Вопрос готовности',ruin_ready:'Вопрос готовности',ruin_cue:'Сигнал Ruin',
  ruin_confirmed:'Ruin подтверждён',ruin_marked:'Нажатие R',
  event_started:'Начало события',final_started:'Начало финала',
  final_confirmed:'Финал подтверждён',final_timer_disabled:'Автоподтверждение финала отключено',
  finished:'Завершение',confirmed:'Досрочное подтверждение',interrupted:'Событие прервано',
  paused:'Пауза',resumed:'Возобновление',continued:'Игрок продолжил',
  penalty_triggered:'Назначено пенальти',penalty_started:'Начало пенальти',penalty_ended:'Конец пенальти',
  pattern_continued:'Продолжение паттерна',media_shown:'Показ локального медиа',lube_confirmed:'Задание выполнено'};
const taskEntries = new Set(['temporary_started','pattern','countdown','edge_ready','event_started',
  'final_started','credited','rest','lube_confirmed','interrupted']);
const sources = {manual:'вручную',automatic:'автоматически',penalty:'пенальти',final:'финал'};
const GAME_UI_PROTOCOL = 5;
const soundFrameLifetime = .35;
const handyClockError = 'Handy требует стабильного соединения с задержкой до 1 секунды.';
const TRACK_PX_PER_SECOND = 372;
const TRACK_CLOCK_CORRECTION = .08;
const TRACK_FADE_SECONDS = .12;
const fmt = t => [Math.floor(t/60),Math.floor(t)%60].map(n=>String(n).padStart(2,'0')).join(':');
const patternLabel = pattern => ({warmup:'Ровный',edge_approach:'Подход к Edge',edge_hold:'Замедление',
  double:'Ровный · 2×',triple:'Ровный · 3×',relaxed:'Ровный · расслабление',
  acceleration:'Ровный · ускорение'})[pattern] ?? patterns[pattern?.split(':',1)[0]] ?? '';

// Keep a shared mixer identity across views of this browser profile.
const audioSourceKey='edging-hub-mixer-id';
let audioSource=crypto.randomUUID(), audioSequence=0;
try {
  audioSource=localStorage.getItem(audioSourceKey) ?? audioSource;
  localStorage.setItem(audioSourceKey,audioSource);
} catch { /* The current document can still save its mixer settings. */ }

function nextAudioSequence() {
  // Convert the document clock to a shared origin so requests stay ordered after navigation.
  return audioSequence=Math.max(audioSequence+1,Math.floor((performance.timeOrigin+performance.now())*1000));
}

function logText(e) {
  if (e.kind==='media_shown' && e.source==='telegram')
    return 'Показ из Telegram · '+({photo:'Фото',gif:'GIF',video:'Видео'}[e.media] ?? 'Медиа');
  if (e.kind==='ruin_timer') return e.enabled ? 'Автоподтверждение Ruin включено' : 'Автоподтверждение Ruin отключено';
  if (e.kind==='dialogue') return 'Реплика №'+e.id+' · '+e.text;
  return [entries[e.kind] ?? e.kind,events[e.event],patterns[e.pattern],e.name,sources[e.source],
    e.bpm != null && e.bpm+' BPM', e.seconds != null && e.seconds+' с',
    e.gap != null && 'Gap '+e.gap+' с', reasons[e.reason]].filter(Boolean).join(' · ');
}

export function sessionReport(result, exit, exitLabel='К генераторам') {
  const panel=el('article',undefined,'card');
  panel.append(el('h1',reasons[result.reason] ?? result.reason));
  if (result.final) panel.append(el('h2',events[result.final]));
  const farewell=result.journal.findLast(entry=>entry.kind==='dialogue' && entry.trigger==='finish');
  if (farewell) panel.append(el('p',farewell.text));
  panel.append(el('p',fmt(result.elapsed)+' · Edge '+result.counts.edge+' · Ruin '+result.counts.ruin+' · Full '+result.counts.full));
  const details=el('details',undefined,'section');
  details.append(el('summary','Журнал сессии'));
  const filter=el('input'), filterLabel=el('label',undefined,'toggle'), transcript=el('div');
  filter.type='checkbox';
  filterLabel.append(filter,document.createTextNode('Задачи'));
  function renderTranscript() {
    const rows=document.createDocumentFragment();
    for (const entry of result.journal) {
      if (!filter.checked || taskEntries.has(entry.kind)) rows.append(el('p',fmt(entry.time)+'  '+logText(entry)));
    }
    transcript.replaceChildren(rows);
  }
  filter.onchange=renderTranscript;
  renderTranscript();
  details.append(filterLabel,transcript);
  const done=el('button',exitLabel,'primary');
  done.onclick=exit;
  panel.append(details,done);
  return panel;
}

const glyphs={back:'M11 5 4 12l7 7M4 12h16',previous:'m15.5 5-7 7 7 7',next:'m8.5 5 7 7-7 7',
  eye:'M2 12s4-6 10-6 10 6 10 6-4 6-10 6-10-6-10-6Z M14.5 12a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z',
  eyeOff:'M3 3l18 18M9 6.4A10 10 0 0 1 12 6c6 0 10 6 10 6a15 15 0 0 1-3 3.5M6 8a15 15 0 0 0-4 4s4 6 10 6a10 10 0 0 0 4-.8'};
const icon=name=>`<svg class="game-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${glyphs[name]}"/></svg>`;
const firstMediaWait=3200;

export function openGame(main, preset, remote, back, showResult, notifyRepost, getForecast, account) {
  const local=browserSession(remote,account,()=>ticket,()=>sound.ready,{
    handoff:(...args)=>civet.handoff(...args),close:()=>civet.reset()
  },(data,at)=>{
    serverClock.observe(at,data.visual_clock,at);
    render(data);
    if(document.hidden)syncSound(performance.now(),soundFrameLifetime);
  },message=>{error.textContent=message;},message=>{
    if(!disposed){
      sound.silence();
      window.alert(message);
      back();
    }
  });
  const api=local.api;
  const stage = el('section',undefined,'game-stage');
  stage.innerHTML = `
    <video class="game-media" playsinline loop hidden></video><img class="game-media" alt="" hidden>
    <canvas class="game-media" data-local-gif hidden></canvas>
    <canvas class="motion-effects" aria-hidden="true" hidden></canvas>
    <div class="hud top-left"><div class="screen-controls">
      <button type="button" data-exit aria-label="К карточке запуска" title="К карточке запуска" aria-describedby="game-exit-help">${icon('back')}<span>К карточке</span></button>
      <span id="game-exit-help" hidden>Активная сессия приостановится</span>
      <button type="button" data-hide-media aria-label="Скрыть медиа" aria-pressed="false" title="Скрыть медиа">${icon('eye')}</button>
      <button type="button" data-open-handy aria-expanded="false" aria-controls="game-handy" hidden>Handy</button>
      <button type="button" data-open-civet aria-expanded="false" aria-controls="game-civet" hidden>Civet</button>
      <button type="button" data-stop-session hidden>Завершить</button>
    </div>
      <div class="glass session-card"><small data-name></small></div>
      <div class="task-card glass" data-task hidden role="complementary" aria-label="Текущее задание">
        <div role="status"><strong data-task-title></strong><span data-task-stage></span></div>
        <span class="task-time" data-task-left hidden></span>
        <progress aria-label="Ход фазы" hidden></progress>
      </div></div>
    <div class="hud top-right"><div class="glass"><time>00:00</time><strong data-phase></strong><small data-view-only hidden>Просмотр сессии</small></div></div>
    <div class="game-bottom">
    <p class="game-dialogue glass" data-dialogue role="status" hidden></p>
    <div class="hud bottom-left"><div class="play-controls">
      <button data-pause></button><button data-repost type="button" aria-label="Репост в Telegram" aria-keyshortcuts="L"
        aria-pressed="false" disabled><span aria-hidden="true">♥</span> <span aria-hidden="true">L</span></button>
      </div><div class="marker-controls"><button data-action="E" aria-label="E · Edge" title="Отметить Edge (E)">E<span> · Edge</span></button>
      <button data-action="R" aria-label="R · Ruin" title="Отметить Ruin (R)">R<span> · Ruin</span></button><button data-action="O" aria-label="O · Premature orgasm" title="Отметить ранний оргазм (O)">O<span> · Ранний</span></button></div></div>
    <div class="hud bottom-right"><div class="motion-pair"><canvas class="motion-scene" width="112" height="144" aria-hidden="true" hidden></canvas>
      <div class="glass civet-motion" data-civet-motion role="group" aria-label="Давление Civet" hidden>
        <span class="civet-probe" aria-hidden="true"></span><span data-civet-value>Нет данных</span>
      </div></div>
      <small class="glass" data-civet-hint role="status" hidden></small>
      <button type="button" data-civet-false hidden>Ложный Edge</button>
      <button type="button" data-civet-artifact hidden>Пометить помеху</button>
      <div class="glass" data-counts></div>
      <small class="glass" data-media-status>Медиа не выбрано</small>
      <a class="glass" data-telegram-link target="_blank" rel="noopener noreferrer" hidden>Открыть в Telegram</a>
      <small class="glass" data-repost-status role="status" hidden></small>
      <button data-retry-media hidden>Включить видео</button>
      <button type="button" data-telegram-audio hidden>Включить звук видео</button>
      <button type="button" data-sound hidden>Включить метроном</button>
      <button type="button" data-open-mixer aria-expanded="false" aria-controls="game-mixer">Звук и медиа</button></div>
    <section id="game-mixer" class="glass mixer" aria-label="Звук и медиа" hidden>
        <div class="mixer-heading"><strong>Звук и медиа</strong><button type="button" data-close-mixer>Готово</button></div>
        <label>Метроном <input data-click type="range" min="0" max="100" value="65"></label>
        <label>Медиа <input data-volume type="range" min="0" max="100" value="70"></label>
        <label>Локальное медиа <input data-file type="file" accept="image/*,video/*"></label>
        <button data-telegram-media hidden>Вернуться к Telegram</button></section>
    </div>
    <div class="edge-countdown glass" data-edge-countdown hidden>
      <span>Приготовься к эджингу</span><strong></strong>
    </div>
    <button type="button" class="media-arrow previous" data-prev-media aria-label="Предыдущее медиа" hidden>${icon('previous')}</button>
    <button type="button" class="media-arrow next" data-next-media aria-label="Следующее медиа" hidden>${icon('next')}</button>
    <p class="media-placeholder glass" data-media-placeholder role="status" hidden></p>
    <div class="game-center"><h1 tabindex="-1"></h1><p data-duration-estimate hidden>Считаем длительность…</p>
      <p data-handy-mode role="status" hidden></p>
      <p data-civet-mode role="status" hidden></p>
      <p data-preparing role="status" hidden>Готовим первое медиа…</p>
      <p data-cue hidden></p><p data-refill-status role="status" hidden></p><button data-primary class="primary"></button>
      <label class="edge-auto" data-edge-auto hidden>
        <input type="checkbox" aria-label="Автоподтверждение Edge"><span></span>
      </label></div>
    <small class="game-error" data-storage role="status"></small><small class="game-error" data-error role="status"></small>
    <div class="beat-readout glass" data-beat-readout tabindex="0" role="group" aria-label="Темп метронома" hidden><span data-pattern></span><strong data-bpm>0 BPM</strong><small data-tempo-cap hidden></small></div>
    <div class="beat-track" aria-label="Дорожка метронома"><div class="beats"></div><i class="pointer"></i></div>`;
  main.append(stage);
  const q = selector=>stage.querySelector(selector);
  // Chrome can defer :active until after a touch is released.
  for (const block of [q('[data-beat-readout]'),q('.game-center')]) {
    const touch=event=>block.toggleAttribute('data-touching',event.targetTouches.length>0);
    for (const type of ['touchstart','touchend','touchcancel']) block.addEventListener(type,touch,{passive:true});
  }
  const updateMotion=gameMotion(stage,q('.motion-scene'),q('.motion-effects'));
  const updateCivetMotion=civetMotion(q('[data-civet-motion]'));
  const handyButton=q('[data-open-handy]');
  const handy=handyPanel(api,{session:()=>({ticket,game:gameId}),
    stop:()=>lab?.selection.series ? back() : send('handy_stop'),managed:Boolean(account),
    onMode(withHandy,label) {
      if (label) {
        const badge=q('[data-handy-mode]');
        badge.textContent=label;
        badge.hidden=Boolean(state);
      }
      if (ticket && !state) refreshForecast(withHandy);
    }});
  handy.form.id='game-handy';
  handy.form.classList.add('glass');
  handy.form.hidden=true;
  stage.append(handy.form);
  const civet=civetPanel(api,q('[data-open-civet]'),()=>ticket,()=>gameId,handy.usesHandy,account,updateCivetMotion);
  const lab=account?.diagnostic;
  const useCivet=lab ? lab.selection.civet : account?.useCivet;
  const civetMode=q('[data-civet-mode]');
  let preparingDevices=false, preparedTicket, requireCivet=Boolean(useCivet && !lab);
  async function prepareDevices(data) {
    if ((!lab && !useCivet) || !ticket || !data.available || state || preparedTicket===ticket) return;
    const owner=preparedTicket=ticket;
    const current=()=>!disposed && !sleeping && ticket===owner && !state;
    preparingDevices=primary.disabled=true;
    try {
      if (useCivet && (civetDevice.state==='connected' || requireCivet || lab?.selection.series)) {
        requireCivet=true;
        civetMode.hidden=false;
        civetMode.textContent='Civet · ждём данные…';
        lab?.stage('civet_link');
        if (!await civet.attach()) throw Error('Нет свежих данных Civet. Проверьте подключение датчика.');
      }
      if (lab) {
        lab.stage('handy_status');
        await handy.load();
        if (lab.selection.handy && !handy.usesHandy()) throw Error('Подключите Handy в аккаунте.');
      }
      if (!current()) return;
      preparingDevices=primary.disabled=false;
      if (requireCivet) civetMode.textContent='Civet · поток активен';
      lab?.stage('ready');
      lab?.ready();
    } catch (err) {
      if (!current()) return;
      preparingDevices=primary.disabled=false;
      if (requireCivet && !civet.streaming) civetMode.textContent='Civet · нет данных';
      error.textContent=err.message;
      if (lab?.selection.series) lab.fail();
    }
  }
  const serviceMarks=civetMarkers(api,()=>ticket,()=>gameId,at=>serverClock.inputEstimate(at));
  q('.bottom-left').append(serviceMarks);
  stage.append(civet.panel);
  q('[data-open-civet]').addEventListener('click',()=>showHandy(false));
  function showHandy(open) {
    if (open) civet.show(false);
    handy.form.hidden=!open;
    handyButton.setAttribute('aria-expanded',String(open));
    if (open) handy.load();
  }
  handyButton.onclick=()=>showHandy(handy.form.hidden);
  const primary=q('[data-primary]'), pause=q('[data-pause]'), video=q('video'), picture=q('img');
  const finishButton=q('[data-stop-session]');
  const localCanvas=q('[data-local-gif]');
  const heart=q('[data-repost]'), repostStatus=q('[data-repost-status]');
  const edgeAuto=q('[data-edge-auto] input');
  const track=q('.beat-track'), dots=q('.beats'), error=q('[data-error]');
  const rhythm=q('[data-pattern]'), bpm=q('[data-bpm]'), cap=q('[data-tempo-cap]');
  const taskCard=q('[data-task]'), taskTitle=q('[data-task-title]'), taskStage=q('[data-task-stage]');
  const taskLeft=q('[data-task-left]'), taskProgress=taskCard.querySelector('progress');
  const dialogue=q('[data-dialogue]'), cue=q('[data-cue]'), prompt=q('h1');
  const refillStatus=q('[data-refill-status]');
  let previousRefill=null,refillConnecting=false;
  const duration=q('[data-duration-estimate]'), counters=q('[data-counts]');
  let forecastRequest=0;
  const mediaStatus=q('[data-media-status]'),mediaRetry=q('[data-retry-media]');
  const mediaLevel=q('[data-volume]'), clickLevel=q('[data-click]'), telegramButton=q('[data-telegram-media]');
  const eye=q('[data-hide-media]'), previousMedia=q('[data-prev-media]'), nextMedia=q('[data-next-media]');
  const mixer=q('.mixer'), mixerButton=q('[data-open-mixer]'), mixerClose=q('[data-close-mixer]');
  const soundButton=q('[data-sound]'), sound=new BrowserMetronome();
  const placeholder=q('[data-media-placeholder]'), preparing=q('[data-preparing]');
  const telegram=new TelegramPlayer(stage,mediaStatus,q('[data-telegram-audio]'),mediaLevel,gameElapsed,syncRepost,showBackdrop);
  if (account?.diagnostic) {
    telegram.diagnostic=local.diagnostic;
    sound.onBeat=account.diagnostic.onBeat;
  }
  let socket, ticket, frame, state, beat, received=performance.now(), raf, retry, disposed=false;
  let serverClock=new ServerClock();
  let gameId, ownedGameId, localURL, busy=false, ending=false, sleeping=false;
  const audioPending=new Map();
  let mediaFailed=false, startingVideo=false, pauseRequested=false;
  let mediaHidden=false, pendingLocalFrame, localGif;
  let repostSerial=0, startup;
  let timerChange=null;
  const keys=[...stage.querySelectorAll('[data-action]')];
  const markers=new Map();
  const retiringMarkers=new Map();
  let trackClock=0, trackFrameAt=performance.now(), trackMoving=false;
  function refreshForecast(withHandy=handy.usesHandy()) {
    const request=++forecastRequest;
    duration.textContent='Считаем длительность…';
    getForecast(withHandy).then(text=>{
      if (request===forecastRequest) duration.textContent=text==='Оценка недоступна' ? text : 'Примерная длительность · '+text;
    });
  }
  function mediaPlay() {
    if (!localURL || mediaFailed) return;
    const playing=!sleeping && !disposed && !pauseRequested && document.visibilityState==='visible' &&
        ticket && frame?.control && state && !['paused','question','finished'].includes(state.phase);
    if (localGif && !localCanvas.hidden) {
      if (playing) localGif.play();
      else localGif.pause();
    }
    if (video.hidden) return;
    if (playing) {
      if (video.paused && !startingVideo) {
        const activeURL=localURL;
        startingVideo=true;
        video.play().catch(err=>{
          if (activeURL!==localURL || err.name==='AbortError') return;
          mediaFailed=true;
          mediaStatus.textContent=err.name==='NotAllowedError'?'Браузер ожидает нажатия':'Не удалось воспроизвести видео';
          mediaRetry.hidden=err.name!=='NotAllowedError';
        }).finally(()=>{if (activeURL===localURL) startingVideo=false;});
      }
    } else video.pause();
  }
  function syncMedia() {
    const permitted=!disposed && !sleeping && ticket && state && frame?.control && state.phase!=='finished';
    const settings=frame?.media_settings;
    const lease=permitted && settings?.telegram && !localURL ?
      {ticket,session:state.id,settings,local:local.active && !account?.diagnostic} : null;
    const running=lease && !pauseRequested && !['paused','question'].includes(state.phase) &&
      document.visibilityState==='visible';
    telegram.update(lease,running);
    if (!lease && !localURL) mediaStatus.textContent=mediaHidden?'Медиа скрыто':
      settings?.telegram?'Медиа во вкладке управления':'Источники медиа не выбраны';
    showBackdrop();
    eye.disabled=!state;
    previousMedia.hidden=nextMedia.hidden=!lease;
    telegramButton.hidden=!(permitted && localURL && settings?.telegram);
    syncRepost();
    mediaPlay();
  }

  function showBackdrop() {
    const message=mediaStatus.textContent || 'Готовим первое медиа…';
    const promptVisible=!q('.game-center').hidden || !q('[data-edge-countdown]').hidden;
    placeholder.hidden=!state || mediaHidden || !!localURL || telegram.hasFrame() || promptVisible;
    mediaStatus.hidden=!placeholder.hidden;
    const copy=placeholder.hidden?'':message;
    if (placeholder.textContent!==copy) placeholder.textContent=copy;
  }

  function showMixer(open, focus=true) {
    mixer.hidden=!open;
    mixerButton.setAttribute('aria-expanded',String(open));
    if (focus) (open ? mixerClose : mixerButton).focus();
  }

  function syncRepost() {
    const channel=frame?.repost_target;
    const item=telegram.repostable();
    const target=channel && `tg:${channel.account}:${channel.peer}`;
    const status=item?.reposts?.get(target);
    heart.disabled=!channel || !item || !!frame?.repost_locked || !!status;
    heart.title=channel ? 'Репост в «'+channel.title+'» (L)' : 'Выберите канал для репостов в настройках';
    heart.setAttribute('aria-pressed',String(status==='sent'));
    previousMedia.disabled=!telegram.canNavigate(-1);
    nextMedia.disabled=!telegram.canNavigate(1);
    return {item, channel, target};
  }

  heart.onclick=async()=>{
    const {item, channel, target}=syncRepost();
    if (heart.disabled) return;
    const serial=++repostSerial;
    item.reposts??=new Map();
    item.reposts.set(target,'sending');
    syncRepost();
    repostStatus.textContent='Отправляем в «'+channel.title+'»…';
    repostStatus.hidden=false;
    try {
      await telegram.repost(item,channel.selection);
      item.reposts.set(target,'sent');
      notifyRepost('Отправлено в «'+channel.title+'»');
    } catch (err) {
      item.reposts.delete(target);
      const message=err.status ? err.message : 'Не удалось отправить медиа в Telegram';
      notifyRepost(message,true);
    } finally {
      if (serial===repostSerial) repostStatus.hidden=true;
      if (!disposed) syncRepost();
    }
  };
  function clearMedia() {
    video.pause();
    if (localURL) {
      video.removeAttribute('src'); video.load(); picture.removeAttribute('src');
      URL.revokeObjectURL(localURL); localURL=null;
    }
    picture.hidden=video.hidden=localCanvas.hidden=true;
    localGif?.close();
    localGif=null;
    pendingLocalFrame=null;
    mediaFailed=startingVideo=false; mediaRetry.hidden=true;
    mediaStatus.textContent='Медиа не выбрано';
  }
  mediaRetry.onclick=()=>{mediaRetry.hidden=true;mediaFailed=false;mediaPlay();};
  for (const target of [video,picture]) target.onerror=()=>{
    if (!localURL || target.hidden) return;
    mediaFailed=true; mediaRetry.hidden=true;
    mediaStatus.textContent='Не удалось открыть файл. Выберите другое медиа.';
  };
  q('[data-file]').onchange=e=>{
    const file=e.target.files[0];
    if (!file || !ticket || !frame?.control) return;
    clearMedia();
    localURL=URL.createObjectURL(file);
    syncMedia();
    mediaStatus.textContent='Загрузка медиа…';
    const target=file.type.startsWith('image/') ? picture : video;
    const selected=localURL;
    const player=ticket;
    const receipt=crypto.randomUUID();
    function shown() {
      if (disposed || player!==ticket || selected!==localURL || !frame?.control) return;
      if (mediaHidden) {
        pendingLocalFrame=shown;
        return;
      }
      if (document.visibilityState==='hidden') {
        document.addEventListener('visibilitychange',shown,{once:true});
        return;
      }
      pendingLocalFrame=null;
      mediaStatus.textContent=file.type==='image/gif'?'GIF':file.type.startsWith('image/')?'Фото':'Видео';
      send('shown',{command_id:receipt,painted_at:performance.now()/1000}).catch(err=>error.textContent=err.message);
    }
    if (file.type==='image/gif' && typeof ImageDecoder!=='undefined') {
      const gif=localGif=new GifPlayer(localCanvas);
      gif.open(file).then(()=>{
        if (gif!==localGif) return;
        localCanvas.hidden=false;
        mediaPlay();
        requestAnimationFrame(()=>requestAnimationFrame(shown));
      }).catch(()=>{
        if (gif===localGif) mediaStatus.textContent='Не удалось открыть GIF. Выберите другое медиа.';
      });
      return;
    }
    if (target===video) video.requestVideoFrameCallback(shown);
    else picture.onload=()=>requestAnimationFrame(()=>requestAnimationFrame(shown));
    target.src=localURL; target.hidden=false; mediaPlay();
  };
  telegramButton.onclick=()=>{
    clearMedia();
    q('[data-file]').value='';
    syncMedia();
  };
  function applyMediaVolume() {
    video.volume=Number(mediaLevel.value)/100;
    telegram.setVolume();
  }
  applyMediaVolume();
  mediaLevel.oninput=()=>{
    applyMediaVolume();
    saveAudioLevel('media_volume',Number(mediaLevel.value));
  };

  async function send(action, fields={}) {
    if (!ticket) throw Error('Соединение восстанавливается');
    const body={ticket,game:gameId,command_id:crypto.randomUUID(),action,
      ui_protocol:GAME_UI_PROTOCOL,...fields};
    if(action==='play' && frame?.browser_available){
      serverClock=new ServerClock();
      return local.start(body);
    }
    return api('live','POST',body);
  }
  async function requireHandyAudio(started) {
    if (!sound.ready) {
      await Promise.race([started, new Promise(resolve=>setTimeout(resolve,600))]);
    }
    if (!sound.ready) throw Error('Включите звук метронома перед запуском Handy');
    if (!local.active && !frame?.browser_available && serverClock.lastProbe &&
        serverClock.noticeDelay(performance.now())===null) throw Error(handyClockError);
    if (document.visibilityState!=='visible') throw Error('Вернитесь во вкладку игры, чтобы запустить Handy');
  }
  async function command(action, startingAudio, inputAt=null, civetOptions=null) {
    if (busy || disposed || !ticket) return false;
    if (action==='resume' && (handy.reconnectPending() || frame?.handy_reconnect_pending)) return false;
    const inputClock=inputAt===null ? null : serverClock.inputEstimate(inputAt);
    const resumeCivet=action==='resume' ? civet.startOptions().civet_browser_link : undefined;
    busy=true;
    finishButton.disabled=true;
    const rearmingHandy=action==='resume' && frame?.handy_resume_ready;
    const resumingHandy=action==='resume' && (frame?.handy_armed || rearmingHandy);
    const waitsForStroke=action==='play' || resumingHandy;
    if (action==='resume' || action==='claim') startingAudio=sound.arm();
    if (action==='pause') {pauseRequested=true;sound.silence();syncMedia();}
    try {
      let fields={};
      if (waitsForStroke) {
        handy.form.inert=true;
        await handy.pendingSave();
        if (disposed) return false;
      }
      if (action==='play') {
        lab?.stage('handy_status');
        fields={preset:preset.id,...await handy.startOptions(),...(civetOptions ?? civet.startOptions())};
        if (fields.handy) {
          lab?.stage('audio');
          await requireHandyAudio(startingAudio);
        }
        lab?.stage('ready');
      }
      if (resumingHandy) {
        fields=handy.confirmedOptions();
        if (rearmingHandy) fields.handy=true;
        if (resumeCivet) fields.civet_browser_link=resumeCivet;
        await requireHandyAudio(startingAudio);
      }
      if (disposed) return false;
      if (inputClock) fields.input_clock=inputClock;
      const response=await send(action,fields);
      if (disposed) return false;
      gameId=response.id;
      if (action==='pause' && response.phase!=='paused') {pauseRequested=false;syncMedia();}
      if (action==='play' || action==='claim') ownedGameId=response.id;
      error.textContent='';
      return true;
    } catch(err) {
      error.textContent=err.message;
      if (action==='play' && !state && lab?.selection.automatic) lab.fail();
      else if (action==='play' && !state && handy.expectsDevice()) showHandy(true);
      if (action==='pause') {pauseRequested=false;syncMedia();}
      return false;
    }
    finally {
      if (waitsForStroke) handy.form.inert=false;
      busy=false;
      finishButton.disabled=false;
    }
  }

  async function startGame() {
    if (startup || busy || !ticket || state || preparingDevices) return;
    if (requireCivet && !civet.streaming) {
      error.textContent='Нет свежих данных Civet. Переподключите датчик или измените выбор перед запуском.';
      if (lab?.selection.series) lab.fail('civet_samples');
      return;
    }
    const startingAudio=sound.arm();
    const civetOptions=civet.startOptions();
    if (!preset.media.sources.length || !preset.media.formats.length)
      return command('play',startingAudio,null,civetOptions);
    const controller=new AbortController();
    startup=controller;
    primary.disabled=true;
    preparing.hidden=false;
    const deadline=setTimeout(()=>controller.abort(),firstMediaWait);
    try {
      while (!controller.signal.aborted && !state) {
        const status=await api('telegram/prepare/'+preset.id,'POST',{},undefined,controller.signal);
        if (status.playable ?? (status.ready>0)) break;
        await new Promise(resolve=>setTimeout(resolve,180));
      }
    } catch { /* The neutral media background covers a disconnected source or a timeout. */ }
    finally {
      clearTimeout(deadline);
      startup=null;
      primary.disabled=!ticket;
      preparing.hidden=true;
    }
    if (!disposed && !state) await command('play',startingAudio,null,civetOptions);
  }
  async function saveAudioLevel(field,value) {
    const sequence=nextAudioSequence();
    audioPending.set(field,sequence);
    try {
      await api('settings/audio','PUT',{source:audioSource,sequence,field,value});
    } catch(err) {
      if (!disposed && audioPending.get(field)===sequence) error.textContent=err.message;
    } finally {
      if (audioPending.get(field)===sequence) audioPending.delete(field);
    }
  }
  clickLevel.oninput=()=>{
    const value=Number(clickLevel.value);
    sound.level(value/100);
    saveAudioLevel('metronome_volume',value);
  };

  function beatMoment(dt) {
    if (!beat?.ticks) return {active:null,clock:0};
    const delay=beat.delay ?? 0;
    const moving=Boolean(beat.moving && ticket && dt>=delay);
    const elapsed=moving ? dt-delay : 0;
    const next=beat.next;
    return {active:next && elapsed>=next.in_seconds ? next : beat,clock:beat.clock+elapsed,moving};
  }
  function gameElapsed(dt=(performance.now()-received)/1000) {
    return state.elapsed+(ticket && !frame?.handy_waiting && !['paused','question','finished'].includes(state.phase) ? dt : 0);
  }
  function retireMark({node,when}) {
    const span=Math.min(TRACK_FADE_SECONDS,when-trackClock);
    node.removeAttribute('data-beat');
    retiringMarkers.set(node,{when,end:trackClock+span,span});
  }
  function moveTrack(ticks, clock, now, moving) {
    const delta=Math.max(0,(now-trackFrameAt)/1000);
    trackFrameAt=now;
    const continued=moving && trackMoving;
    if (continued) {
      // The playback clock keeps running between packets. Distribute small arrival jitter over frames.
      const next=trackClock+delta;
      const correction=delta*TRACK_CLOCK_CORRECTION;
      trackClock=next+Math.max(-correction,Math.min(correction,clock-next));
    } else {
      trackClock=clock;
      for (const mark of retiringMarkers.keys()) mark.remove();
      retiringMarkers.clear();
    }
    trackMoving=moving;
    const width=track.clientWidth, visible=new Set();
    const position=when=>width/2+(when-trackClock)*TRACK_PX_PER_SECOND;
    for (const [ordinal,when,hit] of ticks ?? []) {
      const x=position(when);
      if (x < -12 || x > width+12) continue;
      let mark=markers.get(ordinal);
      const kind=hit?'hit':'quiet';
      const future=continued && when>trackClock;
      const replacing=mark && future && mark.when>trackClock &&
        (Math.abs(when-mark.when)>2e-6 || mark.node.className!==kind);
      if (replacing) {
        // A pattern switch can replace speculative beats. Retire the old geometry in motion.
        retireMark(mark);
        mark=null;
      }
      if (!mark) {
        const node=dots.appendChild(el('i'));
        node.dataset.beat=String(ordinal);
        // Fade newly previewed ticks in place; routine arrivals enter from the right edge.
        mark={node,when,appearing:future && (replacing || x<width-12) ? trackClock : null};
        markers.set(ordinal,mark);
      }
      visible.add(ordinal);
      mark.when=when;
      if (mark.node.className!==kind) mark.node.className=kind;
      mark.node.style.transform=`translateX(${x}px)`;
      if (mark.appearing!==null) {
        const span=Math.min(TRACK_FADE_SECONDS,when-mark.appearing);
        const opacity=span>0 ? Math.min(1,(trackClock-mark.appearing)/span) : 1;
        mark.node.style.opacity=opacity<1 ? String(opacity) : '';
        if (opacity===1 || !continued) {
          mark.appearing=null;
          mark.node.style.opacity='';
        }
      }
    }
    for (const [ordinal,mark] of markers) {
      if (visible.has(ordinal)) continue;
      if (continued && mark.when>trackClock && position(mark.when)<=width+12) retireMark(mark);
      else mark.node.remove();
      markers.delete(ordinal);
    }
    for (const [node,{when,end,span}] of retiringMarkers) {
      const x=position(when);
      if (trackClock>=end || x>width+12) {
        node.remove();
        retiringMarkers.delete(node);
      } else {
        node.style.transform=`translateX(${x}px)`;
        node.style.opacity=String((end-trackClock)/span);
      }
    }
  }
  function beatAge(now) {
    const receiptAge=Math.max(0,(now-received)/1000);
    return beat?.moving ? serverClock.frameAge(beat.sent_at,now) ?? receiptAge : receiptAge;
  }

  function beatTicks(age) {
    return beat && (beat.stop_in==null || age<beat.stop_in) ? beat.ticks : null;
  }

  function syncSound(now, horizon) {
    const age=beatAge(now);
    const ticks=beatTicks(age);
    if (ticks && beat.moving && frame?.control && ticket && !pauseRequested && now-received<soundFrameLifetime*1000) {
      if (document.visibilityState==='visible' && !frame.handy_armed) sound.recover(now);
      sound.update(ticks,beatMoment(age).clock,now,Math.max(0,(beat.delay ?? 0)-age),horizon);
    } else sound.silence(!ticks);
    soundButton.hidden=!frame?.control || frame.handy_armed || !state || state.phase==='finished' ||
      sound.ready || sound.volume===0;
  }

  function draw(now=performance.now()) {
    if (disposed) return;
    const receiptAge=Math.max(0,(now-received)/1000);
    const dt=beatAge(now);
    if (state) q('time').textContent=fmt(gameElapsed(receiptAge));
    const ticks=beatTicks(dt);
    const {active,clock,moving}=beatMoment(dt);
    const label=patternLabel(active?.pattern ?? state?.pattern);
    const shownBpm=(state?.bpm && ticks ? active.bpm : 0)+' BPM';
    if (rhythm.textContent!==label) rhythm.textContent=label;
    if (bpm.textContent!==shownBpm) bpm.textContent=shownBpm;
    moveTrack(ticks,clock,now,Boolean(ticks && moving));
    const control=frame?.control && ticket && !pauseRequested && !sleeping && receiptAge<.35 &&
      document.visibilityState==='visible';
    const live=Boolean(control && !['paused','question','finished'].includes(state?.phase));
    const visualAge=serverClock.frameAge(frame?.visual_clock,now) ?? receiptAge;
    const stopAt=beat?.stop_in==null ? Infinity : beat.clock+beat.stop_in-(beat.delay ?? 0);
    updateMotion({game:state?.id,handy:frame?.handy_selected,model:frame?.handy_model,
      motion:frame?.handy_motion,ticks:frame?.manual_motion,clock,
      stopAt,serverNow:(frame?.visual_clock ?? 0)+visualAge,live,moving,cues:frame?.outcome_effects ?? []});
    if (document.visibilityState==='visible') syncSound(now);
    raf=requestAnimationFrame(draw);
  }
  function syncPromptTimer() {
    const phase=state?.phase;
    const visible=phase==='edge_ready' && frame?.control && !state.civet_wait;
    const enabled=visible && state.auto_confirm;
    if (!visible || timerChange?.phase!==phase || (timerChange?.sent && timerChange.enabled===enabled)) timerChange=null;
    q('[data-edge-auto]').hidden=!visible;
    edgeAuto.disabled=timerChange!==null;
    edgeAuto.checked=timerChange?.enabled ?? enabled;
    q('[data-edge-auto] span').textContent=enabled && state.seconds_left!=null ?
      'Автоподтверждение через '+state.seconds_left+' с' : 'Автоподтверждение';
  }
  function renderTask(task) {
    taskCard.hidden=!task;
    if (!task) return;
    const title=task.phase==='rest' || task.phase==='ruin_final_rest'?'Перерыв':events[task.event];
    const detail=state.full_confirm_allowed?'Ожидание подтверждения':taskStages[task.phase] ?? '';
    if (taskTitle.textContent!==title) taskTitle.textContent=title;
    if (taskStage.textContent!==detail) taskStage.textContent=detail;
    taskLeft.hidden=task.remaining==null;
    taskLeft.textContent=taskLeft.hidden ? '' : 'Осталось '+Math.ceil(task.remaining)+' с';
    taskProgress.hidden=!(task.duration>0);
    if (!taskProgress.hidden) {
      taskProgress.max=task.duration;
      taskProgress.value=task.duration-task.remaining;
    }
  }
  function render(data) {
    if (disposed || ending) return;
    if(data.browser_busy){
      if(lab && busy)return;
      primary.disabled=true;
      error.textContent='Игра уже открыта в другой вкладке. Дождитесь завершения сессии.';
      return;
    }
    if(data.browser_available && !frame?.browser_available && !data.state) local.warm().catch(()=>{});
    frame=data;
    if(data.browser_local){
      q('[data-exit]').setAttribute('aria-label','Завершить игру');
      q('[data-exit]').title='Завершить игру';
      q('[data-exit] span').textContent='Выйти';
      q('#game-exit-help').textContent='Потребуется подтверждение завершения';
    }
    const incoming=data.state;
    state=incoming && (incoming.phase!=='finished' || incoming.id===gameId) ? incoming : null;
    if (state) gameId=state.id;
    stage.toggleAttribute('data-ready',!state);
    beat=state?data.beat:null; received=performance.now();
    dots.hidden=!beat?.mask.length;
    const phase=state?.phase;
    const canConfigure=ticket && (data.control || (!state && data.available));
    handyButton.hidden=!canConfigure || (data.browser_local && !data.browser_handy);
    if (handyButton.hidden && !handy.form.hidden) showHandy(false);
    civet.update(Boolean(data.civet_available && canConfigure && !data.civet_blind),Boolean(state),
      data.civet_browser,data.civet_browser_link,data);
    civetMode.hidden=Boolean(state || !requireCivet);
    if (!civetMode.hidden && !preparingDevices) {
      const text=civet.streaming?'Civet · поток активен':'Civet · нет данных';
      if (civetMode.textContent!==text) civetMode.textContent=text;
    }
    serviceMarks.hidden=!data.civet_markers;
    const civetSample=data.civet_motion?.sample;
    const age=civetSample ? serverClock.frameAge(civetSample.received_ns/1e9,performance.now()) : null;
    if (!civet.localActive) updateCivetMotion(data.control ? data.civet_motion : null,age===null?null:age*1000);
    const falseEdge=q('[data-civet-false]');
    falseEdge.hidden=!data.civet_auto_id;
    falseEdge.onclick=()=>send('civet_false_edge',{civet_candidate:data.civet_auto_id})
      .catch(err=>{error.textContent=err.message;});
    const artifact=q('[data-civet-artifact]');
    artifact.hidden=!(data.control && data.civet_blind && state && phase!=='finished');
    artifact.onclick=async()=>{
      artifact.disabled=true;
      try { await api('civet/calibration/marker','POST',{ticket,kind:'movement'});error.textContent='Метка помехи записана'; }
      catch(err) {error.textContent=err.message;}
      finally {artifact.disabled=false;}
    };
    const civetHint=q('[data-civet-hint]');
    civetHint.hidden=!(data.civet_handy_lost || data.civet_hint || state?.civet_fallback);
    civetHint.textContent=data.civet_handy_lost ? 'Связь с Civet потеряна. Управление Handy отключено.'
      : state?.civet_fallback ? 'Движение заблокировано. Подтверди Edge вручную.'
      : data.civet_hint==='early' ? 'Civet · возможен ранний Edge' : 'Civet · проверь начало Edge';
    handy.updateGame(Boolean(state),Boolean(data.handy_armed),data.handy_status,data.handy_effective_stroke,
      data.handy_reconnect_version ?? null,Boolean(data.handy_resume_ready));
    if (!data.control || phase==='paused') pauseRequested=false;
    q('[data-name]').textContent=state?data.name:preset.name;
    const phaseLabel=q('[data-phase]');
    const taskHasPhase=state?.task && phase!=='paused' && phase!=='rest';
    phaseLabel.textContent=data.handy_waiting ? 'Готовим Handy к запуску…' : phase ?
      [!taskHasPhase && phases[phase],state.penalty && 'Пенальти'].filter(Boolean).join(' · ') : 'Перед стартом';
    phaseLabel.hidden=!phaseLabel.textContent;
    renderTask(state?.task);
    q('[data-beat-readout]').hidden=!state;
    cap.hidden=state?.tempo_cap==null;
    cap.textContent=cap.hidden ? '' : 'Предел '+state.tempo_cap+' BPM';
    counters.hidden=!state || state.hide_event_counts;
    counters.textContent=counters.hidden ? '' : 'E '+state.counts.edge+'  ·  R '+state.counts.ruin+'  ·  O '+state.counts.full;
    duration.hidden=Boolean(state || !ticket);
    q('[data-handy-mode]').hidden=Boolean(state || !account || !q('[data-handy-mode]').textContent);
    if (!duration.hidden && !forecastRequest) refreshForecast();
    q('.bottom-left').hidden=q('.bottom-right').hidden=!state;
    const blindLost=data.browser_local && data.civet_blind && !data.civet_browser_link && !data.civet_refill;
    const refill=data.control && phase==='paused' ? (blindLost?'lost':data.civet_refill) : null;
    pause.disabled=Boolean(refill) || !data.control || !state?.actions.includes(phase==='paused'?'resume':'pause') ||
      Boolean(data.handy_reconnect_pending) || handy.reconnectPending();
    pause.textContent=phase==='paused'?'P · Продолжить':'P · Пауза';
    for (const key of keys) key.disabled=data.handy_waiting || !data.control || !state?.actions.includes(key.dataset.action);
    mixerButton.hidden=!data.control;
    if (!data.control && !mixer.hidden) showMixer(false,false);
    q('[data-file]').disabled=!ticket || !data.control;
    q('[data-storage]').textContent=data.storage_message ?? '';
    if (!audioPending.has('metronome_volume')) {
      clickLevel.value=data.volume;
      sound.level(data.volume/100);
    }
    if (!audioPending.has('media_volume') && data.media_volume!==undefined &&
        Number(mediaLevel.value)!==data.media_volume) {
      mediaLevel.value=data.media_volume;
      applyMediaVolume();
    }
    if (!data.control && localURL) clearMedia();
    const question=phase==='question', edgeReady=phase==='edge_ready';
    const fullConfirm=state?.full_confirm_allowed;
    const ruinConfirm=phase==='ruin_active', lubeConfirm=phase==='lube';
    const ready=edgeReady || ruinConfirm || fullConfirm || lubeConfirm;
    const claim=state && !data.control && data.available;
    q('[data-view-only]').hidden=!(state && !data.control && !claim);
    q('.game-center').classList.toggle('edge-prompt',Boolean(ready));
    q('.game-center').classList.toggle('refill-prompt',Boolean(refill));
    q('.game-center').hidden=!!state && !question && !ready && !claim && !refill;
    mixerButton.disabled=Boolean(question || ready || claim || refill);
    if ((question || ready || claim || refill) && !mixer.hidden) {
      const focused=mixer.contains(document.activeElement);
      showMixer(false,false);
      if (focused) requestAnimationFrame(()=>{
        if (!primary.hidden && !primary.disabled) primary.focus();
      });
    }
    const refillCopy={
      pump:['Подкачай пробку',data.civet_refill_handy
        ?'Игра на паузе. После проверки давления подтверди запуск Handy.'
        :'Игра на паузе. После подкачки игра продолжится, когда давление стабилизируется.','Подкачал'],
      settling:['Проверяем давление',data.civet_refill_handy
        ?'Не подкачивай. После проверки можно будет снова запустить Handy.'
        :'Не подкачивай. Игра продолжится, когда давление стабилизируется.'],
      ready:['Давление восстановлено','Игра продолжится с места паузы.',
        data.handy_armed || data.handy_resume_ready?'Продолжить с Handy':'Продолжить'],
      lost:['Нет связи с Civet',blindLost && data.civet_handy_lost
        ?'Сначала восстанови Civet. Для игры с Handy подключи его повторно перед продолжением.':
        blindLost?'После подключения нажми «Продолжить».':
        'Игра на паузе. После подключения проверь давление ещё раз.',
        refillConnecting?'Подключаем…':'Переподключить Civet'],
      handy_stopping:['Останавливаем Handy','Дождись подтверждения остановки.'],
      handy_unconfirmed:['Остановка Handy не подтверждена','Проверь устройство и восстанови связь через меню Handy.'],
    }[refill];
    const title=refillCopy?.[0] ?? (!state ? preset.name : claim?'Сессия приостановлена':
      fullConfirm?'Давай, кончай':ruinConfirm?'Разрушь свой оргазм':lubeConfirm?'Нанеси смазку':
      edgeReady?'Ты уже на краю?':state.question ?? '');
    if (prompt.textContent!==title) prompt.textContent=title;
    refillStatus.hidden=!refillCopy;
    const refillDescription=refillCopy?.[1] ?? '';
    if (refillStatus.textContent!==refillDescription) refillStatus.textContent=refillDescription;
    if (refill && refill!==previousRefill &&
        (!previousRefill || document.activeElement===document.body || prompt.parentElement.contains(document.activeElement))) {
      prompt.focus({preventScroll:true});
    }
    previousRefill=refill;
    const line=state?.dialogue?.text ?? '';
    const inPrompt=Boolean(fullConfirm || ruinConfirm) && !claim;
    const destination=inPrompt ? cue : dialogue;
    cue.hidden=destination!==cue || !line || line.replace(/[.!?]+$/u,'')===title;
    const dimHud=Boolean(state && data.control && phase!=='paused' && phase!=='finished' &&
      !data.handy_waiting && !data.civet_handy_lost && !state.civet_fallback);
    q('[data-beat-readout]').classList.toggle('hud-fade',dimHud);
    q('.game-center').classList.toggle('hud-fade',dimHud && Boolean(ready || question));
    dialogue.hidden=destination!==dialogue || !line || Boolean(ready || question || claim || refill);
    if (destination.textContent!==line) destination.textContent=line;
    if (refillCopy) {
      primary.hidden=!refillCopy[2];
      primary.disabled=!ticket || Boolean(data.handy_reconnect_pending) || refillConnecting;
      if (primary.textContent!==(refillCopy[2] ?? '')) primary.textContent=refillCopy[2] ?? '';
      primary.onclick=async event=>{
        if (refill!=='lost') {
          await command(refill==='pump'?'civet_refill_done':'resume',undefined,event.timeStamp);
          return;
        }
        refillConnecting=true;
        primary.disabled=true;
        primary.textContent='Подключаем…';
        try {
          await civet.reconnect();
          error.textContent='';
        } catch (err) {
          error.textContent=err.message;
        } finally {
          refillConnecting=false;
        }
      };
    } else {
      primary.textContent=!state?'Начать сессию':claim?'Вернуть управление':ruinConfirm?'Испорчен':lubeConfirm?'Нанес':
        fullConfirm?'Я кончил':edgeReady?'Да (Z)':'Продолжить';
      primary.hidden=!!state && !claim && (!(question || ready) || !data.control);
      primary.disabled=!ticket || preparingDevices || !!startup || (data.handy_waiting && !claim) || (edgeReady && !state.edge_confirm_allowed);
      primary.onclick=event=>!state?startGame():command(claim?'claim':fullConfirm?'confirm_full':
        ruinConfirm?'confirm_ruin_active':lubeConfirm?'confirm_lube':
          edgeReady?'confirm_edge':'continue',undefined,event.timeStamp);
    }
    q('[data-edge-countdown]').hidden=phase!=='countdown';
    if (phase==='countdown') q('[data-edge-countdown] strong').textContent=state.seconds_left;
    syncPromptTimer();
    finishButton.hidden=!state || phase==='finished' || !data.control;
    syncMedia();
    if (phase==='finished') finishView();
  }

  async function finishView() {
    ending=true;
    try {
      if(local.active){
        q('[data-storage]').textContent='Сохраняем результат…';
        if(!await local.finish())return;
      }
      await showResult(gameId);
    } catch(err) {ending=false;error.textContent=err.message;}
  }
  function keydown(e) {
    if (e.key==='Escape' && !handy.form.hidden) {
      e.preventDefault();
      showHandy(false);
      handyButton.focus();
      return;
    }
    if (e.key==='Escape' && !civet.panel.hidden) {
      e.preventDefault();
      civet.show(false);
      q('[data-open-civet]').focus();
      return;
    }
    if (handy.form.contains(e.target) && e.code!=='KeyP') return;
    if (civet.panel.contains(e.target) && e.code!=='KeyP') return;
    if (e.key==='Escape' && !mixer.hidden) {
      e.preventDefault();
      showMixer(false);
      return;
    }
    if (e.repeat || e.altKey || e.ctrlKey || e.metaKey ||
        e.target.matches('textarea,select,input:not([type="range"]):not([type="file"]):not([type="checkbox"]),[contenteditable="true"]')) return;
    if (e.code==='KeyZ' && state?.phase==='edge_ready' && !primary.hidden && !primary.disabled) {
      e.preventDefault();
      command('confirm_edge',undefined,e.timeStamp);
      return;
    }
    if (e.code==='KeyL' && !heart.disabled) {
      e.preventDefault();
      heart.click();
      return;
    }
    const marker=keys.find(k=>'Key'+k.dataset.action===e.code);
    if (marker && !marker.disabled && state) {e.preventDefault();command(marker.dataset.action,undefined,e.timeStamp);}
    if (e.code==='KeyP') {
      e.preventDefault();
      if (!state) primary.click();
      else if (!pause.disabled) pause.click();
    }
  }
  for (const key of keys) key.onclick=event=>command(key.dataset.action,undefined,event.timeStamp);
  edgeAuto.onchange=async()=>{
    const change={enabled:edgeAuto.checked,phase:state.phase,sent:false};
    timerChange=change;
    syncPromptTimer();
    const action=change.enabled?'enable_edge_timer':'wait_for_e';
    const sent=await command(action);
    if (timerChange!==change) return;
    if (sent) change.sent=true;
    else timerChange=null;
    syncPromptTimer();
  };
  pause.onclick=event=>command(state.phase==='paused'?'resume':'pause',undefined,event.timeStamp);
  mixerButton.onclick=()=>showMixer(mixer.hidden);
  mixerClose.onclick=()=>showMixer(false);
  soundButton.onclick=()=>sound.arm();
  finishButton.onclick=event=>command('stop_session',undefined,event.timeStamp);
  previousMedia.onclick=()=>telegram.navigate(-1);
  nextMedia.onclick=()=>telegram.navigate(1);
  eye.onclick=()=>{
    mediaHidden=!mediaHidden;
    stage.classList.toggle('media-hidden',mediaHidden);
    eye.setAttribute('aria-pressed',String(mediaHidden));
    const label=mediaHidden?'Показать медиа':'Скрыть медиа';
    eye.setAttribute('aria-label',label);
    eye.title=label;
    eye.querySelector('path').setAttribute('d',glyphs[mediaHidden?'eyeOff':'eye']);
    telegram.setHidden(mediaHidden);
    showBackdrop();
    if (!mediaHidden && pendingLocalFrame) requestAnimationFrame(()=>requestAnimationFrame(()=>pendingLocalFrame?.()));
  };
  q('[data-exit]').onclick=()=>{
    if(lab)return back();
    if(local.active){
      if(state && window.confirm('Завершить локальную сессию и перейти к результатам?')) command('stop_session');
    }else back();
  };
  function visibilityChanged() {
    if(local.active){local.pulse();return;}
    if (document.visibilityState!=='visible' && frame?.handy_clock_challenge && socket?.readyState===WebSocket.OPEN) {
      socket.send('handy_not_visible:'+frame.handy_clock_challenge);
    }
    syncSound(performance.now(), document.visibilityState==='visible' ? undefined : soundFrameLifetime);
    syncMedia();
  }
  function dispose() {
    if (disposed) return;
    const closed=lab && socket && socket.readyState!==WebSocket.CLOSED ? new Promise(resolve=>{
      const timeout=setTimeout(()=>resolve(false),4000);
      socket.addEventListener('close',event=>{
        clearTimeout(timeout);
        resolve(event.wasClean);
      },{once:true});
    }) : true;
    local.dispose();
    disposed=true;
    const released=civet.close();
    updateCivetMotion(null);
    civet.show(false);
    startup?.abort();
    clearTimeout(retry); cancelAnimationFrame(raf); socket?.close(); syncMedia(); clearMedia();
    sound.close();
    document.removeEventListener('visibilitychange',visibilityChanged);
    document.removeEventListener('keydown',keydown);
    window.removeEventListener('pagehide',sleep); window.removeEventListener('pageshow',wake);
    return Promise.all([closed,released]).then(results=>results.every(ok=>ok!==false));
  }
  function sleep() {
    if(local.active) local.hide();
    civet.close();
    updateCivetMotion(null);
    serviceMarks.hidden=true;
    civet.show(false);
    sleeping=true; clearTimeout(retry); sound.silence(); syncMedia(); socket?.close();
  }
  function wake(event) {
    if (event.persisted && !disposed && sleeping) {sleeping=false;connect();}
  }
  function connect() {
    const address=(location.protocol==='https:'?'wss://':'ws://')+location.host+'/api/live/ws';
    const connection=account ? new WebSocket(address,'edging-hub.'+account.username) : new WebSocket(address);
    socket=connection;
    if(!local.active)serverClock=new ServerClock();
    let lastHeartbeat=-Infinity, lastProbe=-Infinity;
    function probeClock() {
      lastProbe=Math.floor(performance.now());
      connection.send('clock:'+lastProbe);
    }
    function handyHeartbeat(now) {
      if (!frame?.handy_status || !frame?.handy_armed || !frame?.control) return;
      const delivery=serverClock.noticeDelay(now);
      if (!sound.ready) {
        connection.send('handy_audio_unavailable');
      } else if (delivery===null && serverClock.lastProbe) {
        connection.send('handy_clock_unavailable');
        error.textContent=handyClockError;
        lastHeartbeat=now;
      } else if (delivery!==null) {
        connection.send('handy_heartbeat:'+Math.ceil(delivery));
        if (frame.handy_clock_challenge) {
          const visible=document.visibilityState==='visible';
          connection.send((visible?'handy_visible:':'handy_not_visible:')+frame.handy_clock_challenge);
        }
        lastHeartbeat=now;
      }
    }
    connection.onopen=probeClock;
    connection.onmessage=e=>{
      if (socket!==connection || disposed || sleeping) return;
      const data=JSON.parse(e.data);
      if(local.active){
        if(data.ticket)ticket=data.ticket;
        return;
      }
      const now=performance.now();
      if (data.clock_sync) {
        serverClock.observe(data.clock_sync.sent,data.clock_sync.server,now);
        handyHeartbeat(now);
        return;
      }
      if (now-lastProbe>=3000) probeClock();
      if (data.ticket) {
        ticket=data.ticket;
        error.textContent='';
      }
      render(data);
      if (!data.browser_busy) void prepareDevices(data);
      // WebSocket delivery keeps a short audio queue filled while Chrome suspends drawing.
      if (document.visibilityState!=='visible') syncSound(performance.now(), soundFrameLifetime);
      if (!sound.ready || now-lastHeartbeat>=500) handyHeartbeat(now);
      if (data.ticket && data.available && state && state.id===ownedGameId) command('claim');
    };
    connection.onclose=event=>{
      if (socket!==connection || disposed) return;
      if (lab?.selection.series) {
        lab.fail('live_socket');
        return;
      }
      if(local.active){
        if(event.code===1008){
          void local.revoked();
          return;
        }
        if(!sleeping)retry=setTimeout(connect,1200);
        return;
      }
      if (!sleeping && event.code!==1000) account?.check();
      if (beat?.ticks) {
        const {active,clock}=beatMoment((performance.now()-received)/1000);
        beat={...beat,pattern:active.pattern,bpm:active.bpm,clock:trackMoving?trackClock:clock,next:null,moving:false};
      }
      ticket=null;
      preparingDevices=false;
      civet.close();
      sound.silence();
      showHandy(false); handyButton.hidden=true;
      civet.update(false,false);
      updateCivetMotion(null);
      serviceMarks.hidden=true;
      finishButton.hidden=true;
      frame={...frame,control:false}; pauseRequested=false; syncMedia(); clearMedia();
      q('[data-beat-readout]').classList.remove('hud-fade');
      q('.game-center').classList.remove('hud-fade');
      showMixer(false,false); mixerButton.hidden=true;
      syncPromptTimer();
      q('[data-file]').disabled=primary.disabled=pause.disabled=true;
      for (const key of keys) key.disabled=true;
      error.textContent='Связь прервана. Переподключение…';
      if (!sleeping) retry=setTimeout(connect,500);
    };
  }
  render({state:null,control:false,volume:65,media_volume:70});
  document.addEventListener('keydown',keydown);
  document.addEventListener('visibilitychange',visibilityChanged);
  window.addEventListener('pagehide',sleep); window.addEventListener('pageshow',wake);
  if (account) handy.load();
  connect(); draw();
  return dispose;
}
