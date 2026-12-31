import {GifPlayer} from './gif-player.js';

const labels = {photo:'Фото', gif:'GIF', video:'Видео'};
const retryDelay = 5000;
const videoProgressWait = 10000;
const transferIdleWait = 20000;

async function responseError(response, fallback) {
  const body=await response.json().catch(()=>null);
  const error=Error(typeof body?.detail==='string'?body.detail:fallback);
  const header=response.headers.get('Retry-After');
  if (header) {
    const ms=/^\d+$/.test(header)?Number(header)*1000:Date.parse(header)-Date.now();
    if (Number.isFinite(ms)) error.delay=Math.max(1000,Math.min(ms,2147483000));
  }
  error.status=response.status;
  error.retained=response.headers.get('X-Offer-Retained')==='1';
  return error;
}

export class TelegramPlayer {
  constructor(stage, status, audioButton, volume, gameElapsed, mediaChanged, backdropChanged) {
    this.stage=stage;
    this.status=status;
    this.audioButton=audioButton;
    this.idleVideos=[];
    audioButton.onclick=()=>this.enableVideoSound();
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
    if (lease?.local && this.lease?.local && lease.session===this.lease.session &&
        lease.ticket!==this.lease.ticket) {
      // A browser-owned game can survive a WebSocket reconnect. Offers are ticket-scoped,
      // but the last confirmed image, replay position and cooldown belong to this game.
      const keep=[this.item,this.previous].find(item=>item?.visible && item.confirmed);
      const incoming=this.incoming;
      this.suspend();
      this.cancelLoading();
      this.release(incoming);
      for (const item of [this.item,this.previous]) {
        this.release(item);
        if (item!==keep) this.remove(item);
      }
      this.item=keep;
      this.previous=null;
      if (keep) {
        if (!keep.done && this.target==null && keep.index!=null && keep.index+1<this.historyCount) {
          this.target=keep.index+1;
        }
        keep.detached=true;
        keep.done=true;
        this.currentStatus(keep);
      } else this.setStatus('');
      this.lease=lease;
      this.mediaChanged();
    } else if (lease?.ticket!==this.lease?.ticket || lease?.session!==this.lease?.session) {
      const incoming=this.incoming;
      this.suspend();
      this.cancelWait();
      this.release(this.item);
      this.release(this.previous);
      this.release(incoming);
      this.remove(this.incoming);
      this.incoming=null;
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
    if (this.run) return;
    const run=new AbortController();
    this.run=run;
    if (this.wait) this.countdown(run);
    if (this.previous && !this.item.framePresented) this.keepPlaying(this.previous);
    if (this.item?.skipPending && !this.item.done) this.end(run,this.item,this.item.skipDirection);
    else if (this.item && !this.item.done) this.display(run,this.item);
    else {
      this.keepPlaying(this.item);
      if (this.incoming) this.advance(run);
      else if (!this.replayFailed) this.next(run);
    }
  }

  setHidden(hidden) {
    if (this.hidden===hidden) return;
    this.hidden=hidden;
    this.link.hidden=hidden || !this.link.hasAttribute('href');
    if (!hidden && this.item && !this.item.done) this.paint(this.item);
    this.setVolume();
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
    clearTimeout(this.timer);
    clearTimeout(this.waitTimer);
    this.syncVideoSound();
    this.cancelLoading(this.incoming?.retained);
    for (const item of [this.item,this.previous]) {
      if (!item) continue;
      clearTimeout(item.progressTimer);
      if (item.started!==null) item.elapsed+=performance.now()-item.started;
      item.started=null;
      item.finishing=false;
      item.gif?.pause();
      if (item.node instanceof HTMLVideoElement) item.node.pause();
    }
    if (!this.hidden && this.item && !this.item.painted) this.paint(this.item);
  }

  cancelLoading(keepOffer=false) {
    clearTimeout(this.fetchTimer);
    this.transfer?.abort();
    this.transfer=null;
    if (keepOffer) {
      this.incoming.validating=false;
      return;
    }
    this.remove(this.incoming);
    this.incoming=null;
  }

  remove(item) {
    if (!item) return;
    const {node,url}=item;
    item.events.abort();
    node.remove();
    clearTimeout(item.receiptTimer);
    clearTimeout(item.progressTimer);
    item.gif?.close();
    if (node instanceof HTMLVideoElement) node.pause();
    node.removeAttribute('src');
    if (node instanceof HTMLVideoElement) {
      node.load();
      if (item.framePresented && this.idleVideos.length<2) this.idleVideos.push(node);
    }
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
    for (const item of [this.item,this.previous,this.incoming]) {
      if (!(item?.node instanceof HTMLVideoElement)) continue;
      item.node.volume=Number(this.volume.value)/100;
      const pending=item===this.item && !item.framePresented && this.previous?.node instanceof HTMLVideoElement;
      item.node.muted=this.hidden || pending || item.kind==='gif' || item.mutedByPolicy || Number(this.volume.value)===0;
    }
    this.syncVideoSound();
  }

  syncVideoSound() {
    const item=this.presented();
    this.audioButton.hidden=!(this.run && !this.hidden && item?.framePresented &&
      item.mutedByPolicy && Number(this.volume.value)>0);
  }

  async enableVideoSound() {
    const item=this.presented(), run=this.run;
    if (this.audioButton.hidden || !this.active(run)) return;
    item.node.muted=false;
    try {
      await item.node.play();
      if (!this.active(run) || item!==this.presented()) return;
      item.mutedByPolicy=false;
      this.setVolume();
    } catch {
      if (item===this.presented() && !item.events.signal.aborted) item.node.muted=true;
    }
  }

  presented() {
    return this.item?.framePresented ? this.item : this.previous;
  }

  repostable() {
    const item=this.presented();
    return !this.hidden && this.run && this.active(this.run) && item?.confirmed && !item.detached &&
      !item.node.hidden && item.node.isConnected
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
    const download=path==='next' || path.startsWith('replay/');
    const deadline=download ? null : AbortSignal.timeout(transferIdleWait);
    const signal=download ? run.signal : run ? AbortSignal.any([run.signal,deadline]) : deadline;
    return fetch('/api/telegram/'+path,{method:'POST',cache:'no-store',headers,signal,
      keepalive:path==='release' || path==='shown',body:body && JSON.stringify(body)});
  }

  poll(run, delay) {
    clearTimeout(this.fetchTimer);
    this.fetchTimer=setTimeout(()=>{if (this.active(run)) this.next(run);},delay);
  }

  report(operation,outcome,started,value=0) {
    if (!this.diagnostic) return;
    try {
      this.diagnostic({component:'player',operation,outcome,
        elapsed_ms:Math.round(performance.now()-started),value});
    } catch { /* Diagnostics must not interrupt playback. */ }
  }

  waitForRetry(run,error) {
    const seconds=Math.ceil((error.delay ?? retryDelay)/1000);
    const started=performance.now();
    this.wait={started,until:started+(error.delay ?? retryDelay),seconds};
    this.report('wait','start',started,seconds);
    this.countdown(run);
  }

  countdown(run) {
    const wait=this.wait;
    if (!this.active(run) || !wait) return;
    clearTimeout(this.waitTimer);
    const remaining=wait.until-performance.now();
    if (remaining<=0) {
      this.wait=null;
      this.report('wait','ok',wait.started,wait.seconds);
      this.announce('Ищем следующее медиа…');
      if (this.incoming) this.advance(run);
      else this.next(run);
      return;
    }
    this.announce('Ждём Telegram · '+Math.ceil(remaining/1000)+' с');
    this.waitTimer=setTimeout(()=>this.countdown(run),Math.min(1000,remaining));
  }

  cancelWait() {
    clearTimeout(this.waitTimer);
    if (this.wait) this.report('wait','cancelled',this.wait.started,this.wait.seconds);
    this.wait=null;
  }

  replayFailure(run, index, error) {
    if (error.status===429) {
      this.target=index;
      this.waitForRetry(run,error);
      return;
    }
    const retryable=!error.status || [409,500,502,503,504].includes(error.status);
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

  async defer(run, item, message='Формат медиа недоступен. Ищем следующее…') {
    if (!this.active(run) || (this.incoming!==item && this.item!==item)) return;
    if (item.painted) {
      this.end(run,item);
      return;
    }
    if (this.incoming===item) this.incoming=null;
    this.restorePrevious(item);
    this.remove(item);
    this.mediaChanged();
    this.syncVideoSound();
    await this.rejectOffer(run,item.token,item.index,message);
  }

  async rejectOffer(run,token,index,message) {
    this.announce(message);
    try {
      const response=await this.post('defer',run,token);
      if (response.status!==204) throw await responseError(response,message);
      if (this.active(run)) {
        if (index==null) this.poll(run,0);
        else this.replayFailure(run,index,{status:422});
      }
    } catch(error) {
      if (this.active(run)) {
        if (index==null) this.poll(run,error.delay ?? (error.status===409?0:retryDelay));
        else this.replayFailure(run,index,error);
      }
    }
  }

  async next(run) {
    if (!this.active(run) || this.transfer || this.incoming || this.wait) return;
    const target=this.target;
    const transfer=new AbortController();
    const operation=target==null?'next':'replay';
    const started=performance.now();
    this.report(operation,'start',started);
    let token, timer, readingBody=false;
    const expectData=()=>{
      clearTimeout(timer);
      timer=setTimeout(()=>transfer.abort(),transferIdleWait);
    };
    this.transfer=transfer;
    const current=()=>this.active(run) && this.transfer===transfer;
    try {
      expectData();
      const response=await this.post(target==null?'next':'replay/'+target,transfer);
      if (!current()) return;
      if (response.headers.has('X-History-Count')) {
        this.historyCount=Number(response.headers.get('X-History-Count'));
        this.mediaChanged();
      }
      if (response.status===202 || response.status===204) {
        const buffer=response.status===202?await response.json():{};
        if (!current()) return;
        this.report(operation,'ok',started,response.status);
        if (buffer.message || !this.item || this.item.done) this.announce(buffer.message ||
          (buffer.planned? (this.hasFrame()?'Ищем следующее медиа…':'Готовим первое медиа…'):
            'Подходящих непрочитанных вложений пока нет'));
        this.poll(run,buffer.planned?100:1500);
        return;
      }
      if (!response.ok) throw await responseError(response,'Медиа Telegram недоступно');
      token=response.headers.get('X-Offer');
      const kind=response.headers.get('X-Media-Kind');
      if (!token || !Object.hasOwn(labels,kind)) throw Error();
      expectData();
      const monitored=response.body.pipeThrough(new TransformStream({
        transform(chunk,stream) {
          expectData();
          stream.enqueue(chunk);
        }
      }));
      readingBody=true;
      const blob=await new Response(monitored,{headers:response.headers}).blob();
      readingBody=false;
      clearTimeout(timer);
      if (!current()) return;
      this.report(operation,'ok',started);
      const isVideo=kind==='video' || (kind==='gif' && blob.type.startsWith('video/'));
      const useDecoder=blob.type==='image/gif' && typeof ImageDecoder!=='undefined';
      const node=isVideo ? this.idleVideos.pop() ?? document.createElement('video') :
        document.createElement(useDecoder?'canvas':'img');
      const url=useDecoder?null:URL.createObjectURL(blob);
      const item={node,url,token,kind,duration:Number(response.headers.get('X-Media-Duration')),
        index:target,requestedAt:started,
        notice:decodeURIComponent(response.headers.get('X-Media-Notice') || ''),
        elapsed:0,started:null,painted:false,confirmed:false,mutedByPolicy:false,events:new AbortController()};
      if (useDecoder) item.gif=new GifPlayer(node);
      this.incoming=item;
      node.className='game-media';
      node.dataset.telegramKind=kind;
      node.hidden=true;
      if (this.item) this.item.node.after(node);
      else this.stage.prepend(node);
      node.addEventListener('error',()=>{if (this.run) this.defer(this.run,item);},{signal:item.events.signal});
      const decoded=()=>{
        if (!this.active(run) || this.incoming!==item) return;
        clearTimeout(item.progressTimer);
        item.decoded=true;
        this.advance(run);
      };
      if (!isVideo) item.progressTimer=setTimeout(()=>{
        this.defer(run,item,'Медиа не открылось вовремя. Ищем следующее…');
      }, videoProgressWait);
      if (isVideo) {
        node.playsInline=true;
        node.preload='auto';
        node.loop=kind==='gif';
        this.setVolume();
        node.src=url;
        // Mobile browsers may postpone decoding until playback starts.
        decoded();
      } else if (item.gif) {
        item.gif.open(blob).then(decoded,()=>this.defer(run,item));
      } else {
        node.alt='';
        node.src=url;
        node.decode().then(decoded,()=>this.defer(run,item));
      }
    } catch(error) {
      if (current()) {
        this.report(operation,error.status===429?'rate_limited':'error',started,error.status);
        if (readingBody) {
          const message=transfer.signal.aborted ? 'Файл слишком долго загружается.' : 'Загрузка файла прервалась.';
          await this.rejectOffer(run,token,target,message+' Ищем следующее медиа…');
          return;
        }
        this.announce(this.waitMessage(error));
        if (target!=null) {
          this.replayFailure(run,target,error);
        } else if (error.status===429) this.waitForRetry(run,error);
        else this.poll(run,error.delay ?? (error.status===409?200:retryDelay));
      }
    } finally {
      clearTimeout(timer);
      if (this.transfer===transfer) this.transfer=null;
      else this.report(operation,'cancelled',started);
    }
  }

  async advance(run) {
    const item=this.incoming;
    if (!this.active(run) || this.wait || !item?.decoded || item.validating || (this.item && !this.item.done)) return;
    item.validating=true;
    const started=performance.now();
    this.report('ready','start',started);
    try {
      const signal=AbortSignal.any([run.signal,item.events.signal]);
      const response=await this.post('ready',{signal},item.token);
      if (!this.active(run) || this.incoming!==item) return;
      if (response.status!==204) throw await responseError(response,'Не удалось проверить медиа Telegram');
      this.report('ready','ok',started);
      item.link=response.headers.get('X-Media-Link');
      this.incoming=null;
      this.previous=this.item;
      this.item=item;
      this.target=null;
      this.replayRetries=0;
      this.replayFailed=false;
      this.unavailableHistory.clear();
      this.mediaChanged();
      this.setVolume();
      this.display(run,item);
    } catch(error) {
      if (!this.active(run) || this.incoming!==item) return;
      this.report('ready',error.status===429?'rate_limited':'error',started,error.status);
      if (error.status===429 && error.retained) {
        item.validating=false;
        item.retained=true;
        this.waitForRetry(run,error);
        return;
      }
      this.incoming=null;
      this.remove(item);
      this.announce(this.waitMessage(error,true));
      if (item.index==null && error.status===429) this.waitForRetry(run,error);
      else if (item.index==null) this.poll(run,error.delay ?? (error.status===409?0:retryDelay));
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
    if (this.item) {
      this.currentStatus(this.item);
      if (this.run) this.keepPlaying(this.item);
    }
    else this.setStatus('');
  }

  keepPlaying(item) {
    if (!item?.visible || !this.run) return;
    item.gif?.play();
    const {node}=item;
    if (!(node instanceof HTMLVideoElement)) return;
    node.loop=true;
    if (node.ended) node.currentTime=0;
    if (node.paused) node.play().catch(()=>{
      if (this.run && item===this.presented() && node.paused) {
        item.mutedByPolicy=true;
        node.muted=true;
        this.syncVideoSound();
        node.play().catch(()=>{});
      }
    });
  }

  stopPrevious() {
    const previous=this.previous;
    if (!previous) return;
    previous.gif?.pause();
    if (previous.node instanceof HTMLVideoElement) previous.node.pause();
    this.setVolume();
  }

  display(run,item) {
    const {node}=item;
    const current=()=>this.active(run) && this.item===item && !item.done && !item.finishing;
    let watchProgress;
    const afterPaint=()=>{
      if (!current()) return;
      watchProgress?.();
      item.framePresented=true;
      node.classList.remove('pending-frame');
      this.stopPrevious();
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
    const signal=AbortSignal.any([run.signal,item.events.signal]);
    watchProgress=()=>{
      clearTimeout(item.progressTimer);
      item.progressTimer=setTimeout(()=>{
        if (current()) this.defer(run,item,'Видео не загрузилось вовремя. Ищем следующее медиа…');
      },videoProgressWait);
    };
    let position=node.currentTime;
    const retryPaint=()=>{
      if (current() && item.framePresented && item.started===null && node.readyState>=2) this.paint(item);
    };
    node.addEventListener('playing',retryPaint,{signal});
    node.addEventListener('timeupdate',()=>{
      if (!current() || !item.framePresented) return;
      if (item.started===null) {
        retryPaint();
        return;
      }
      if (node.currentTime===position) return;
      position=node.currentTime;
      watchProgress();
    },{signal});
    // A previous frame stays visible until the incoming video submits its first frame.
    if (item.framePresented) afterPaint();
    else if (node.requestVideoFrameCallback) {
      const frame=node.requestVideoFrameCallback(afterPaint);
      signal.addEventListener('abort',()=>node.cancelVideoFrameCallback(frame),{once:true});
    } else node.addEventListener('playing',afterPaint,{once:true,signal});
    watchProgress();
    node.play().catch(error=>{
      if (!current()) return;
      if (error.name!=='NotAllowedError' || node.muted) throw error;
      item.mutedByPolicy=true;
      node.muted=true;
      console.debug('Telegram video: autoplay requires muted playback');
      return node.play();
    }).catch(error=>{
      if (!current()) return;
      console.debug('Telegram video: playback failed',error.name);
      this.defer(run,item,error.name==='NotAllowedError' ?
        'Браузер заблокировал видео. Ищем следующее медиа…' : undefined);
    });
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
        this.stopPrevious();
        if (run) this.scheduleEnd(run,item);
        return;
      }
      item.visible=true;
      this.currentStatus(item);
      if (!item.painted) {
        this.report('frame','ok',item.requestedAt);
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
    clearTimeout(item.progressTimer);
    this.syncVideoSound();
    clearTimeout(this.timer);
    this.keepPlaying(item);
    const index=item.index ?? this.historyCount;
    const desired=index+direction;
    if (0<=desired && desired<this.historyCount) this.target=desired;
    else this.target=null;
    if (!item.visible) {
      this.release(item);
      this.remove(item);
      this.restorePrevious(item);
    }
    if (this.target!==null) this.restartForReplay();
    else {
      this.release(item);
      if (this.incoming) this.advance(run);
      else this.next(run);
    }
    this.mediaChanged();
  }

  restartForReplay() {
    const incoming=this.incoming;
    this.cancelLoading();
    this.release(incoming);
    this.release(this.item);
    this.next(this.run);
    this.mediaChanged();
  }

  canNavigate(direction) {
    if (!this.run || this.item?.finishing) return false;
    const index=this.item?.index ?? this.historyCount;
    if (this.target!==null) return !!this.wait && this.target!==index+direction && index+direction>=0;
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
      if (item.endRun!==run) node.addEventListener('ended',end,
        {once:true,signal:AbortSignal.any([run.signal,item.events.signal])});
      if (settings.video_mode==='limited') seconds=settings.video_seconds;
    } else if (kind==='gif') {
      const cycle=Number.isFinite(node.duration)?node.duration:duration;
      seconds=settings.gif_mode==='fixed'?settings.gif_seconds:Math.max(settings.gif_min_seconds,cycle || 0);
    } else seconds=settings.photo_seconds;
    if (Number.isFinite(seconds)) this.timer=setTimeout(end,Math.max(0,seconds*1000-elapsed-(performance.now()-started)));
    item.endRun=run;
    if (item.confirmed && (item.index==null || item.index+1>=this.historyCount)) {
      if (this.incoming) this.advance(run);
      else this.next(run);
    }
  }
}
