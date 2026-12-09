import {GifPlayer} from './gif-player.js';

const labels = {photo:'Фото', gif:'GIF', video:'Видео'};
const retryDelay = 5000;

async function responseError(response, fallback) {
  const body=await response.json().catch(()=>null);
  const error=Error(typeof body?.detail==='string'?body.detail:fallback);
  const header=response.headers.get('Retry-After');
  if (header) {
    const ms=/^\d+$/.test(header)?Number(header)*1000:Date.parse(header)-Date.now();
    if (Number.isFinite(ms)) error.delay=Math.max(1000,Math.min(ms,2147483000));
  }
  error.status=response.status;
  return error;
}

export class TelegramPlayer {
  constructor(stage, status, retry, volume, gameElapsed, mediaChanged, backdropChanged) {
    this.stage=stage;
    this.status=status;
    this.retry=retry;
    this.volume=volume;
    this.gameElapsed=gameElapsed;
    this.mediaChanged=mediaChanged;
    this.backdropChanged=backdropChanged;
    this.link=stage.querySelector('[data-telegram-link]');
    this.historyCount=0;
    this.hidden=false;
    this.replayRetries=0;
    this.replayFailed=false;
    this.unavailableHistory=new Set();
  }

  update(lease, running) {
    if (lease?.ticket!==this.lease?.ticket || lease?.session!==this.lease?.session) {
      const incoming=this.incoming;
      this.suspend();
      this.release(this.item);
      this.release(incoming);
      this.remove(this.item);
      this.remove(this.previous);
      this.item=this.previous=null;
      this.historyCount=0;
      this.target=null;
      this.replayRetries=0;
      this.replayFailed=false;
      this.unavailableHistory.clear();
      this.setStatus('');
      this.lease=lease;
    }
    if (!lease || !running) {
      this.suspend();
      return;
    }
    if (this.run || this.transitioning) return;
    const run=new AbortController();
    this.run=run;
    if (this.item?.skipPending && !this.item.done) this.end(run,this.item,this.item.skipDirection);
    else if (this.item && !this.item.done) this.display(run,this.item);
    else if (!this.replayFailed) this.next(run);
  }

  setHidden(hidden) {
    if (this.hidden===hidden) return;
    this.hidden=hidden;
    this.link.hidden=hidden || !this.link.hasAttribute('href');
    if (!hidden && this.item && !this.item.done) this.paint(this.item);
    this.backdropChanged();
    this.mediaChanged();
  }

  hasFrame() {
    return [this.item,this.previous].some(item=>item?.visible && !item.node.hidden && item.node.isConnected);
  }

  announce(message) {
    if (this.status.textContent!==message) this.status.textContent=message;
    this.backdropChanged();
  }

  setStatus(message, url) {
    this.announce(message);
    this.link.hidden=!url || this.hidden;
    if (url) this.link.href=url;
    else this.link.removeAttribute('href');
  }

  currentStatus(item) {
    if (!item) return;
    this.setStatus(['Telegram',labels[item.kind],item.notice].filter(Boolean).join(' · '),item.link);
  }

  active(run) {
    return this.run===run && this.stage.isConnected && document.visibilityState==='visible';
  }

  suspend() {
    if (!this.run) return;
    this.run.abort();
    this.run=null;
    this.loading=false;
    clearTimeout(this.timer);
    clearTimeout(this.fetchTimer);
    this.retry.hidden=true;
    this.remove(this.incoming);
    this.incoming=null;
    for (const item of [this.item,this.previous]) {
      if (!item) continue;
      if (item.started!==null) item.elapsed+=performance.now()-item.started;
      item.started=null;
      item.finishing=false;
      item.gif?.pause();
      if (item.node instanceof HTMLVideoElement) item.node.pause();
    }
    if (!this.hidden && this.item && !this.item.painted) this.paint(this.item);
  }

  remove(item) {
    if (!item) return;
    const {node,url}=item;
    node.remove();
    clearTimeout(item.receiptTimer);
    item.gif?.close();
    if (node instanceof HTMLVideoElement) node.pause();
    node.removeAttribute('src');
    if (node instanceof HTMLVideoElement) node.load();
    if (url) URL.revokeObjectURL(url);
  }

  async release(item) {
    if (!item?.token || item.releasing) return;
    item.releasing=true;
    const lease=this.lease;
    let delay=250;
    while (true) {
      try {
        if ((await this.post('release',null,item.token,lease)).status===204) return;
      } catch { /* A lost response may have arrived after the server released the file. */ }
      await new Promise(resolve=>setTimeout(resolve,delay));
      if (!this.stage.isConnected || (this.lease && (this.lease.ticket!==lease.ticket ||
          this.lease.session!==lease.session))) return;
      delay=Math.min(delay*2,5000);
    }
  }

  setVolume() {
    for (const item of [this.item,this.incoming]) {
      if (item?.node instanceof HTMLVideoElement) item.node.volume=Number(this.volume.value)/100;
    }
  }

  repostable() {
    const item=this.item;
    return !this.hidden && this.run && this.active(this.run) && item?.confirmed && !item.node.hidden && item.node.isConnected
      ? item : null;
  }

  async repost(item, selection) {
    const response=await this.post('repost',null,item.token,this.lease,{selection,clicked_at:performance.now()/1000});
    if (response.status!==204) throw await responseError(response,'Не удалось отправить медиа в Telegram');
  }

  post(path, run, token, lease=this.lease, body) {
    const headers={'Content-Type':'application/json','X-Controller':lease.ticket,'X-Session':lease.session};
    if (token) headers['X-Offer']=token;
    if (path==='next') headers['X-Media-Queue']='next';
    return fetch('/api/telegram/'+path,{method:'POST',cache:'no-store',headers,
      signal:run?.signal,keepalive:path==='release' || path==='shown',body:body && JSON.stringify(body)});
  }

  poll(run, delay) {
    clearTimeout(this.fetchTimer);
    this.fetchTimer=setTimeout(()=>{if (this.active(run)) this.next(run);},delay);
  }

  replayFailure(run, index, error) {
    const retryable=!error.status || [409,429,500,502,503,504].includes(error.status);
    const delay=error.delay ?? 350;
    if (retryable && this.replayRetries<2 && delay<=8000) {
      this.replayRetries++;
      this.target=index;
      this.poll(run,delay);
    } else {
      if ([403,404,422].includes(error.status)) this.unavailableHistory.add(index);
      this.target=null;
      this.replayFailed=true;
      this.mediaChanged();
    }
  }

  async defer(run, item) {
    if (!this.active(run) || (this.incoming!==item && this.item!==item)) return;
    if (item.confirmed) {
      this.end(run,item);
      return;
    }
    if (this.incoming===item) this.incoming=null;
    this.restorePrevious(item);
    this.remove(item);
    this.mediaChanged();
    const message='Формат медиа недоступен. Проверяем другие источники…';
    this.announce(message);
    try {
      const response=await this.post('defer',run,item.token);
      if (response.status!==204) throw await responseError(response,message);
      if (this.active(run)) {
        if (item.index==null) this.poll(run,0);
        else this.replayFailure(run,item.index,{status:422});
      }
    } catch(error) {
      if (this.active(run)) {
        if (item.index==null) this.poll(run,error.delay ?? retryDelay);
        else this.replayFailure(run,item.index,error);
      }
    }
  }

  async next(run) {
    if (!this.active(run) || this.loading || this.incoming) return;
    const target=this.target;
    this.loading=true;
    try {
      const response=await this.post(target==null?'next':'replay/'+target,run);
      if (!this.active(run)) return;
      if (response.headers.has('X-History-Count')) {
        this.historyCount=Number(response.headers.get('X-History-Count'));
        this.mediaChanged();
      }
      if (response.status===202 || response.status===204) {
        const buffer=response.status===202?await response.json():{};
        if (!this.active(run)) return;
        if (buffer.message || !this.item || this.item.done) this.announce(buffer.message ||
          (buffer.planned? (this.hasFrame()?'Ищем следующее медиа…':'Готовим первое медиа…'):
            'Подходящих непрочитанных вложений пока нет'));
        this.poll(run,buffer.planned?100:1500);
        return;
      }
      if (!response.ok) throw await responseError(response,'Медиа Telegram недоступно');
      const token=response.headers.get('X-Offer');
      const kind=response.headers.get('X-Media-Kind');
      if (!token || !Object.hasOwn(labels,kind)) throw Error();
      const blob=await response.blob();
      if (!this.active(run)) return;
      const isVideo=kind==='video' || (kind==='gif' && blob.type.startsWith('video/'));
      const useDecoder=blob.type==='image/gif' && typeof ImageDecoder!=='undefined';
      const node=document.createElement(isVideo?'video':useDecoder?'canvas':'img');
      const url=useDecoder?null:URL.createObjectURL(blob);
      const item={node,url,token,kind,duration:Number(response.headers.get('X-Media-Duration')),
        index:target,
        notice:decodeURIComponent(response.headers.get('X-Media-Notice') || ''),
        elapsed:0,started:null,painted:false,confirmed:false};
      if (useDecoder) item.gif=new GifPlayer(node);
      this.incoming=item;
      node.className='game-media';
      node.dataset.telegramKind=kind;
      node.hidden=true;
      if (this.item) this.item.node.after(node);
      else this.stage.prepend(node);
      node.addEventListener('error',()=>this.defer(run,item),{signal:run.signal});
      const decoded=()=>{
        if (!this.active(run) || this.incoming!==item) return;
        item.decoded=true;
        this.advance(run);
      };
      if (isVideo) {
        node.playsInline=true;
        node.preload='auto';
        node.loop=kind==='gif';
        node.muted=kind==='gif';
        this.setVolume();
        node.addEventListener('loadeddata',decoded,{once:true,signal:run.signal});
        node.src=url;
      } else if (item.gif) {
        try {await item.gif.open(blob);} catch {this.defer(run,item); return;}
        decoded();
      } else {
        node.alt='';
        node.src=url;
        try {await node.decode();} catch {this.defer(run,item); return;}
        decoded();
      }
    } catch(error) {
      if (this.active(run)) {
        this.announce(this.waitMessage(error));
        if (target!=null) {
          this.replayFailure(run,target,error);
        } else this.poll(run,error.delay ?? (error.status===409?200:retryDelay));
      }
    } finally {
      if (this.active(run)) this.loading=false;
    }
  }

  async advance(run) {
    const item=this.incoming;
    if (!this.active(run) || !item?.decoded || item.validating || (this.item && !this.item.done)) return;
    item.validating=true;
    try {
      const response=await this.post('ready',run,item.token);
      if (!this.active(run) || this.incoming!==item) return;
      if (response.status!==204) throw await responseError(response,'Не удалось проверить медиа Telegram');
      item.link=response.headers.get('X-Media-Link');
      this.incoming=null;
      this.previous=this.item;
      this.item=item;
      this.target=null;
      this.replayRetries=0;
      this.replayFailed=false;
      this.unavailableHistory.clear();
      this.mediaChanged();
      this.display(run,item);
    } catch(error) {
      if (!this.active(run) || this.incoming!==item) return;
      this.incoming=null;
      this.remove(item);
      this.announce(this.waitMessage(error,true));
      if (item.index==null) this.poll(run,error.delay ?? (error.status===409?0:retryDelay));
      else this.replayFailure(run,item.index,error);
    }
  }

  waitMessage(error,checkingOffer=false) {
    if (checkingOffer && error.status===409 &&
        ['Сообщение уже прочитано','Предложение устарело','Вложение Telegram изменилось'].includes(error.message))
      return 'Ищем следующее медиа…';
    if (error.status===429) return 'Ждём Telegram · '+error.message;
    return error.status?error.message:'Медиа Telegram недоступно. Повторная попытка…';
  }

  restorePrevious(item) {
    if (this.item!==item) return;
    this.item=this.previous;
    this.previous=null;
    if (this.item) this.currentStatus(this.item);
    else this.setStatus('');
  }

  display(run,item) {
    const {node}=item;
    const afterPaint=()=>{
      if (!this.active(run) || this.item!==item) return;
      item.framePresented=true;
      node.classList.remove('pending-frame');
      this.paint(item);
    };
    if (!item.framePresented && this.previous && node instanceof HTMLVideoElement) node.classList.add('pending-frame');
    node.hidden=false;
    item.gif?.play();
    if (!(node instanceof HTMLVideoElement)) {
      afterPaint();
      return;
    }
    if (node.ended && item.confirmed) {
      this.end(run,item);
      return;
    }
    // A video already painted before a pause can be confirmed from its visible still frame.
    if (item.framePresented) afterPaint();
    else {
      const frame=node.requestVideoFrameCallback(afterPaint);
      run.signal.addEventListener('abort',()=>node.cancelVideoFrameCallback(frame),{once:true});
    }
    const play=()=>node.play().catch(error=>{
      if (!this.active(run)) return;
      if (error.name!=='NotAllowedError') {
        this.defer(run,item);
        return;
      }
      this.retry.hidden=false;
      this.announce('Браузер ожидает нажатия');
      this.retry.addEventListener('click',()=>{this.retry.hidden=true;play();},{once:true,signal:run.signal});
    });
    play();
  }

  paint(item) {
    const lease=this.lease;
    requestAnimationFrame(()=>requestAnimationFrame(()=>{
      if (!lease || this.lease!==lease || this.item!==item || item.done || item.finishing || item.node.hidden) return;
      if (!this.stage.isConnected || document.visibilityState!=='visible') return;
      if (!item.node.getClientRects().length ||
          (item.node instanceof HTMLVideoElement && (!item.framePresented || item.node.readyState<2 ||
            item.node.classList.contains('pending-frame')))) return;
      // A pause stops playback, but the already revealed frame can still be visible.
      const run=this.run;
      if (run) item.started??=performance.now();
      if (this.hidden && !item.painted) {
        if (run) this.scheduleEnd(run,item);
        return;
      }
      item.visible=true;
      this.currentStatus(item);
      if (!item.painted) {
        item.painted=true;
        item.paintedAt=performance.now()/1000;
        item.shownAt=this.gameElapsed();
      }
      if (item.confirmed) {
        if (run) this.scheduleEnd(run,item);
      } else this.confirm(item);
    }));
  }

  async confirm(item) {
    const lease=this.lease;
    if (!lease || this.item!==item || item.confirming) return;
    const current=()=>this.lease===lease && this.item===item && this.stage.isConnected;
    item.confirming=true;
    clearTimeout(item.receiptTimer);
    try {
      const response=await this.post('shown',null,item.token,lease,{elapsed:item.shownAt,painted_at:item.paintedAt});
      if (!current()) return;
      if (response.status!==204) throw await responseError(response,'Не удалось подтвердить показ Telegram');
      item.confirmed=true;
      this.remove(this.previous);
      this.previous=null;
      item.index=Number(response.headers.get('X-History-Index'));
      this.historyCount=Number(response.headers.get('X-History-Count'));
      this.mediaChanged();
      if (this.run && this.active(this.run) && item.started!==null) this.scheduleEnd(this.run,item);
    } catch(error) {
      if (!current()) return;
      if (error.status===409 || error.status===403) {
        this.release(item);
        this.remove(item);
        this.restorePrevious(item);
        this.announce(this.waitMessage(error,true));
        this.mediaChanged();
        if (this.run) this.poll(this.run,200);
        return;
      }
      this.announce(error.status?error.message:'Ожидание подтверждения показа Telegram…');
      item.receiptTimer=setTimeout(()=>{
        if (current()) this.confirm(item);
      },error.delay ?? retryDelay);
    } finally {
      item.confirming=false;
    }
  }

  async end(run,item,direction=1) {
    if (!this.active(run) || this.item!==item || item.done || item.finishing) return;
    if (item.painted && !item.confirmed) {
      item.direction=direction;
      return;
    }
    item.finishing=true;
    this.mediaChanged();
    if (!item.confirmed) {
      item.skipPending=true;
      item.skipDirection=direction;
      item.node.hidden=true;
      if (this.previous) {
        this.currentStatus(this.previous);
        this.announce('Ищем следующее медиа…');
      } else this.setStatus('Ищем следующее медиа…');
      try {
        const response=await this.post('skip',run,item.token);
        if (response.status!==204 && response.status!==409) throw await responseError(response,'Не удалось пропустить медиа');
      } catch(error) {
        if (this.active(run)) {
          item.finishing=false;
          this.timer=setTimeout(()=>this.end(run,item,direction),error.delay ?? retryDelay);
        }
        return;
      }
      if (!this.active(run) || this.item!==item) return;
    }
    item.skipPending=false;
    item.done=true;
    item.finishing=false;
    clearTimeout(this.timer);
    const {node}=item;
    item.gif?.pause();
    if (node instanceof HTMLVideoElement) node.pause();
    const index=item.index ?? this.historyCount;
    const desired=index+direction;
    if (0<=desired && desired<this.historyCount) this.target=desired;
    else this.target=null;
    if (!item.visible) {
      this.release(item);
      this.remove(item);
      this.restorePrevious(item);
    }
    if (this.target!==null) await this.restartForReplay();
    else {
      this.release(item);
      if (this.incoming) this.advance(run);
      else this.next(run);
    }
    this.mediaChanged();
  }

  async restartForReplay() {
    const incoming=this.incoming;
    this.transitioning=true;
    this.suspend();
    try {
      await Promise.all([this.release(incoming),this.release(this.item)]);
    } finally {
      this.transitioning=false;
      this.mediaChanged();
    }
  }

  canNavigate(direction) {
    if (!this.run || this.target!==null || this.item?.finishing) return false;
    const index=this.item?.index ?? this.historyCount;
    return direction===1 ? Boolean(this.replayFailed || (this.item && !this.item.done)) : index>0;
  }

  navigate(direction) {
    if (!this.canNavigate(direction)) return;
    if (!this.item || this.item.done) {
      const adjacent=(this.item?.index ?? this.historyCount)+direction;
      let desired=adjacent;
      while (this.unavailableHistory.has(desired)) desired+=direction;
      // At the oldest frame, allow a retry if access to that item can return.
      if (desired<0) desired=adjacent;
      this.target=desired>=0 && desired<this.historyCount ? desired : null;
      this.replayRetries=0;
      this.replayFailed=false;
      this.restartForReplay();
    } else this.end(this.run,this.item,direction);
  }

  scheduleEnd(run,item) {
    const {node,kind,duration,elapsed,started}=item;
    const requested=item.direction;
    if (requested!=null && item.confirmed) {
      item.direction=null;
      this.end(run,item,requested);
      return;
    }
    const settings=this.lease.settings;
    const end=()=>this.end(run,item);
    clearTimeout(this.timer);
    let seconds;
    if (kind==='video') {
      if (node.ended) {end();return;}
      if (item.endRun!==run) node.addEventListener('ended',end,{once:true,signal:run.signal});
      if (settings.video_mode==='limited') seconds=settings.video_seconds;
    } else if (kind==='gif') {
      const cycle=Number.isFinite(node.duration)?node.duration:duration;
      seconds=settings.gif_mode==='fixed'?settings.gif_seconds:Math.max(settings.gif_min_seconds,cycle || 0);
    } else seconds=settings.photo_seconds;
    if (Number.isFinite(seconds)) this.timer=setTimeout(end,Math.max(0,seconds*1000-elapsed-(performance.now()-started)));
    item.endRun=run;
    if (item.confirmed && (item.index==null || item.index+1>=this.historyCount)) this.next(run);
  }
}
