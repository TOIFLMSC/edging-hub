import {el} from './editor.js';
import {action, connectTelegram} from './telegram-account.js';

const kinds = {channel:'Канал', group:'Группа', user:'Личный чат'};
export const readNotice = 'После показа Telegram отметит прочитанными это сообщение и более ранние записи в том же чате или теме форума, включая тексты и пропущенные медиа.';
const sourceLimit = 200;

function folderStrip(signal, activate, toggle) {
  const bar = el('div', undefined, 'source-folder-bar');
  const row = el('div', undefined, 'source-folders');
  row.setAttribute('role', 'group');
  row.setAttribute('aria-label', 'Папки Telegram');
  const left = action('‹', () => row.scrollBy({left:-row.clientWidth * .75}));
  const right = action('›', () => row.scrollBy({left:row.clientWidth * .75}));
  left.setAttribute('aria-label', 'Прокрутить папки влево');
  right.setAttribute('aria-label', 'Прокрутить папки вправо');
  bar.append(row, left, right);
  bar.hidden = true;
  const controls = [];
  function scrollState() {
    left.disabled = row.scrollLeft <= 1;
    right.disabled = row.scrollLeft >= row.scrollWidth - row.clientWidth - 1;
  }
  row.addEventListener('scroll', scrollState, {passive:true, signal});
  const resize = new ResizeObserver(scrollState);
  resize.observe(row);
  signal.addEventListener('abort', () => resize.disconnect(), {once:true});
  return {
    bar,
    show(folders, replace = false) {
      if (controls.length && !replace) return;
      const scroll = row.scrollLeft;
      if (replace) {
        controls.length = 0;
        row.replaceChildren();
      }
      for (const {id, title} of [{id:null,title:'Все'}, ...folders]) {
        const pill = el('div', undefined, 'source-folder');
        const button = action(title, () => activate(id));
        const count = el('small', '', 'source-folder-count');
        let checkbox;
        if (id !== null) {
          const label = el('label', undefined, 'source-folder-check');
          checkbox = el('input');
          checkbox.type = 'checkbox';
          checkbox.onchange = () => toggle(id, title);
          label.append(checkbox);
          pill.append(label);
          count.setAttribute('aria-hidden', 'true');
          button.append(count);
        }
        pill.append(button);
        row.append(pill);
        controls.push({id,title,pill,button,checkbox,count});
      }
      bar.hidden = false;
      row.scrollLeft = scroll;
      scrollState();
    },
    sync(active, counts, complete, pending) {
      for (const {id,title,pill,button,checkbox,count} of controls) {
        pill.dataset.active = String(active === id);
        button.setAttribute('aria-pressed', String(active === id));
        if (!checkbox) continue;
        const {size = 0, selected = 0} = counts.get(id) ?? {};
        checkbox.checked = complete && size > 0 && selected === size;
        checkbox.indeterminate = selected > 0 && !checkbox.checked;
        checkbox.disabled = pending !== null || (complete && !size);
        checkbox.setAttribute('aria-label', (checkbox.checked ? 'Снять выбор со всех источников папки «'
          : 'Выбрать все источники папки «') + title + '»');
        count.textContent = selected ? (complete ? `${selected}/${size}` : String(selected)) : '';
      }
      scrollState();
    }
  };
}

function avatar(source) {
  const node = el('span', undefined, 'source-avatar');
  node.setAttribute('aria-hidden', 'true');
  node.textContent = source.title.trim().split(/\s+/u).slice(0, 2)
    .map(word => Array.from(word)[0]).join('').toLocaleUpperCase() || '#';
  return node;
}

function visibleAvatars(cache, signal) {
  const entries = new WeakMap();
  const visible = new Set();
  const observers = new Map();
  const downloading = new Set();
  let failed = new Set();
  let retryAt = 0, wake;
  function onVisibility(changes) {
    for (const {target, isIntersecting} of changes) {
      const entry = entries.get(target);
      if (!entry) continue;
      if (isIntersecting) visible.add(target);
      else {
        visible.delete(target);
        entry.node.querySelector('img')?.remove();
      }
    }
    pump();
  }

  function draw(node, blob) {
    const photo = el('img');
    const url = URL.createObjectURL(blob);
    photo.alt = '';
    photo.onload = () => URL.revokeObjectURL(url);
    photo.onerror = () => { URL.revokeObjectURL(url); photo.remove(); };
    photo.src = url;
    node.append(photo);
  }
  async function download(url) {
    downloading.add(url);
    const failuresAtStart = failed;
    try {
      const response = await fetch(url, {signal});
      if (response.status === 429) {
        pause(Number(response.headers.get('Retry-After')) || 1);
      } else if (response.ok) {
        const blob = await response.blob();
        cache.set(url, blob);
        if (cache.size > 128) cache.delete(cache.keys().next().value);
      } else failuresAtStart.add(url);
    } catch { failuresAtStart.add(url); }
    finally { downloading.delete(url); pump(); }
  }
  function pump() {
    if (signal.aborted) return;
    for (const card of visible) {
      const entry = entries.get(card);
      if (!card.isConnected || card.hidden || entry.node.firstElementChild) continue;
      const bounds = entry.scroller.getBoundingClientRect();
      const rect = card.getBoundingClientRect();
      if (rect.top >= bounds.bottom || rect.bottom <= bounds.top) continue;
      const cached = cache.get(entry.url);
      if (cached) {
        cache.delete(entry.url);
        cache.set(entry.url, cached);
        draw(entry.node, cached);
      } else if (!downloading.has(entry.url) && !failed.has(entry.url) && downloading.size < 2 && performance.now() >= retryAt) {
        download(entry.url);
      }
    }
  }
  function pause(seconds) {
    retryAt = Math.max(retryAt, performance.now() + 1000 * seconds);
    clearTimeout(wake);
    function resume() {
      const remaining = retryAt - performance.now();
      if (remaining > 0) wake = setTimeout(resume, Math.min(Math.ceil(remaining),2147483000));
      else pump();
    }
    resume();
  }
  signal.addEventListener('abort', () => {
    for (const observer of observers.values()) observer.disconnect();
    clearTimeout(wake);
  }, {once:true});
  return {observe(card, node, url, scroller) {
    entries.set(card, {node, url, scroller});
    let observer = observers.get(scroller);
    if (!observer) {
      observer = new IntersectionObserver(onVisibility, {root:scroller});
      observers.set(scroller, observer);
    }
    observer.observe(card);
  }, forget(card) {
    const entry = entries.get(card);
    if (!entry) return;
    observers.get(entry.scroller).unobserve(card);
    entries.delete(card);
    visible.delete(card);
  }, resetFailures() {
    failed = new Set();
  }, pause};
}

export function telegramPicker(media, api, repost = null) {
  const root = el('div', undefined, 'telegram-picker');
  const opener = el('button', repost ? 'Выбрать канал' : 'Выбрать источники', 'source-opener');
  opener.type = 'button';
  const count = el('span', '', 'source-count');
  count.setAttribute('role', 'status');
  const selectedCount = el('span', '', 'source-count');
  selectedCount.setAttribute('role', 'status');
  const summary = el('div', undefined, 'source-summary');
  summary.append(opener, count);
  const panel = el('div', undefined, 'source-panel');
  panel.id = repost ? 'telegram-repost-panel' : 'telegram-source-panel';
  panel.popover = 'auto';
  panel.setAttribute('role', 'region');
  panel.setAttribute('aria-label', repost ? 'Выбор канала для репостов' : 'Выбор источников Telegram');
  opener.popoverTargetElement = panel;
  opener.setAttribute('aria-controls', panel.id);
  const clear = action('Убрать канал', () => setTarget(null));
  if (repost) {
    summary.append(clear);
    repost.setTarget=setTarget;
  }
  function setTarget(target) {
    repost.target=target;
    updateCount();
  }
  function updateCount(closing=false) {
    if (!repost) {
      const label='Выбрано: '+new Set(media.sources).size;
      const inPanel=!closing && selectedCount.isConnected && panel.matches(':popover-open');
      const summaryLabel=inPanel?'':label;
      const panelLabel=inPanel?label:'';
      if (count.textContent!==summaryLabel) count.textContent=summaryLabel;
      if (selectedCount.textContent!==panelLabel) selectedCount.textContent=panelLabel;
    }
    else {
      count.textContent = repost.target?.title || 'Канал не выбран';
      clear.hidden = !repost.target;
    }
  }
  updateCount();
  root.append(el('h3', repost ? 'Канал Telegram для репостов' : 'Источники Telegram'), summary, panel,
    el('p', repost ? 'Сердечко или L во время игры отправляет сюда текущий кадр или ролик.' : readNotice,
      'source-notice'));

  const content = el('div', undefined, 'source-content');
  const footer = el('div', undefined, 'source-footer');
  const done = action('Готово', () => {panel.hidePopover(); opener.focus({preventScroll:true});});
  footer.append(done);
  const selectedSection = el('section', undefined, 'source-selected');
  const selectedTitle = el('h3', 'Выбранные источники');
  selectedTitle.id = 'telegram-selected-title';
  selectedSection.setAttribute('aria-labelledby', selectedTitle.id);
  const selectedHeader = el('div', undefined, 'source-selected-header');
  selectedHeader.append(selectedTitle, selectedCount);
  const selectedGrid = el('div', undefined, 'source-selected-grid');
  const selectedEmpty = el('p', 'Пока ничего не выбрано.', 'source-empty');
  selectedSection.append(selectedHeader, selectedGrid, selectedEmpty);
  const selectedCards = new Map();
  let removeSelection;
  const warning = el('p', '', 'range-error');
  warning.setAttribute('role', 'alert');
  panel.append(content, warning);
  if (!repost) panel.append(selectedSection, footer);
  let loadNumber = 0;
  let timer;
  let positionListeners;
  let sourceListeners;
  const avatarCache = new Map();
  function waitForTelegram(current, delay, label, resume) {
    const deadline = Date.now() + 1000 * Math.max(1, delay || 0);
    function tick() {
      if (current !== loadNumber || !root.isConnected) return;
      const remaining = deadline - Date.now();
      if (remaining <= 0) { resume(); return; }
      label.textContent = 'Telegram просит подождать ' + Math.ceil(remaining / 1000) + ' с. Затем загрузка продолжится.';
      timer = setTimeout(tick, Math.min(1000, remaining));
    }
    tick();
  }
  function positionPanel() {
    if (!root.isConnected) { positionListeners?.abort(); return; }
    const rect = opener.getBoundingClientRect();
    const viewport = window.visualViewport;
    const top = viewport?.offsetTop || 0;
    const left = viewport?.offsetLeft || 0;
    const width = viewport?.width || document.documentElement.clientWidth;
    const height = viewport?.height || window.innerHeight;
    const panelWidth = Math.min(1180, width - 24);
    const panelHeight = Math.min(720, height - 24);
    const anchoredTop = rect.bottom + 6 + panelHeight <= top + height - 12
      ? rect.bottom + 6 : rect.top - 6 - panelHeight;
    panel.style.width = panelWidth + 'px';
    panel.style.left = Math.max(left + 12, Math.min(rect.left, left + width - panelWidth - 12)) + 'px';
    panel.style.top = Math.max(top + 12, Math.min(anchoredTop, top + height - panelHeight - 12)) + 'px';
    panel.style.maxHeight = panelHeight + 'px';
  }

  function focusCatalog(control) {
    const focused = document.activeElement;
    if (!selectedSection.contains(focused) && focused !== done) control.focus({preventScroll:true});
  }

  function syncSelectedCards(known, photos, pending = false) {
    const selected = new Set(media.sources);
    for (const [id, {card}] of selectedCards) {
      if (selected.has(id)) continue;
      photos?.forget(card);
      card.remove();
      selectedCards.delete(id);
    }
    for (const id of selected) {
      let item = selectedCards.get(id);
      if (!item) {
        const card = action('', () => {
          const next = card.nextElementSibling ?? card.previousElementSibling ?? done;
          const focused = document.activeElement === card;
          media.sources = media.sources.filter(value => value !== id);
          warning.textContent = '';
          removeSelection();
          if (focused) next.focus();
        });
        card.className = 'source-selected-tile';
        card.dataset.selectedSourceId = id;
        selectedGrid.append(card);
        item = {card};
        selectedCards.set(id, item);
      }
      const {card} = item;
      card.disabled = pending;
      const source = known?.get(id);
      if (item.source === source && card.firstChild) continue;
      item.source = source;
      card.classList.toggle('source-selected-unresolved', !source);
      photos?.forget(card);
      const picture = avatar({title:source?.title ?? '?'});
      const label = el('span', undefined, 'source-selected-label');
      label.append(el('span', source?.title ?? id, 'source-title'),
        el('small', source ? kinds[source.kind] : 'Без названия'));
      const cross = el('span', '×', 'source-selected-cross');
      cross.setAttribute('aria-hidden', 'true');
      card.replaceChildren(picture, label, cross);
      card.setAttribute('aria-label', `Убрать источник «${source?.title ?? id}»`);
      card.title = source?.title ?? id;
      if (source?.avatar) photos?.observe(card, picture, source.avatar, selectedGrid);
    }
    selectedGrid.hidden = !selected.size;
    selectedEmpty.hidden = !!selected.size;
    updateCount();
  }

  function showSources(account, current, cached = null) {
    content.replaceChildren();
    const search = el('input');
    Object.assign(search, {type:'search', placeholder:'Поиск по названию', autocomplete:'off'});
    search.setAttribute('aria-label', repost ? 'Поиск каналов для репостов' : 'Поиск источников');
    search.onkeydown = event => { if (event.key === 'Enter') event.preventDefault(); };
    const grid = el('div', undefined, 'telegram-sources-grid');
    grid.setAttribute('role', 'group');
    grid.setAttribute('aria-label', repost ? 'Каналы с правом публикации' : 'Чаты и каналы');
    const empty = el('p', '', 'source-empty');
    empty.setAttribute('role', 'status');
    const progress = el('p', '', 'source-count');
    progress.setAttribute('role', 'status');
    const more = action('Загрузить ещё', fetchPage);
    const toolbar = el('div', undefined, 'source-toolbar');
    toolbar.append(search);
    const scroller = el('div', undefined, 'source-results');
    scroller.append(grid, empty, progress, more);
    content.append(toolbar, scroller);
    if (repost) content.append(footer);
    updateCount();
    sourceListeners = new AbortController();
    const signal = sourceListeners.signal;
    const photos = visibleAvatars(avatarCache, signal);
    const known = new Map();
    const accountPrefix = `tg:${account}:`;
    const cards = [];
    let cursor, busy = false, complete = false, waiting = false, manualRetry = false;
    let wantFolders = !repost, activeFolder = null, pendingFolder = null;
    let generation, refreshing = false;
    const folders = repost ? null : folderStrip(signal, activateFolder, toggleFolder);
    const folderNotice = el('p', '', 'source-folder-notice');
    folderNotice.hidden = true;
    folderNotice.setAttribute('role', 'status');
    if (folders) content.prepend(folders.bar, folderNotice);
    if (!repost) removeSelection = syncSelection;

    function syncSelection() {
      const selected = new Set(media.sources);
      const counts = new Map();
      for (const {card, id, folderIds} of cards) {
        const pressed = selected.has(id);
        card.setAttribute('aria-pressed', String(pressed));
        card.disabled = pendingFolder !== null;
        for (const folder of folderIds) {
          const count = counts.get(folder) ?? {size:0,selected:0};
          count.size++;
          count.selected += Number(pressed);
          counts.set(folder,count);
        }
      }
      folders.sync(activeFolder, counts, complete, pendingFolder);
      done.disabled = pendingFolder !== null;
      syncSelectedCards(known, photos, pendingFolder !== null);
    }

    function activateFolder(id) {
      activeFolder = id;
      search.value = '';
      scroller.scrollTop = 0;
      filter();
      syncSelection();
      if (needsAllPages()) fetchPage();
    }

    function toggleFolder(id, title) {
      warning.textContent = '';
      if (complete) applyFolder(id);
      else {
        pendingFolder = id;
        folderNotice.textContent = `Загружаем все источники папки «${title}»…`;
        folderNotice.hidden = false;
        syncSelection();
        fetchPage();
      }
    }

    function applyFolder(folder, addOnly = false) {
      const members = new Set(cards.filter(({folderIds}) => folderIds.includes(folder)).map(({id}) => id));
      const current = new Set(media.sources);
      const add = addOnly || [...members].some(id => !current.has(id));
      const result = add ? new Set([...current, ...members]) : new Set([...current].filter(id => !members.has(id)));
      if (add && result.size > sourceLimit) warning.textContent = `Папка превысит лимит в ${sourceLimit} источников.`;
      else media.sources = [...result];
      syncSelection();
    }

    function needsAllPages() {
      return activeFolder !== null || pendingFolder !== null || !!search.value.trim() ||
        (!repost && media.sources.some(id => id.startsWith(accountPrefix) && !known.has(id)));
    }

    function clearPendingFolder() {
      pendingFolder = null;
      folderNotice.hidden = true;
    }
    function append(source) {
      if (repost && !source.can_post) return;
      const id = accountPrefix + source.id;
      if (known.has(id)) return;
      known.set(id, source);
      const card = el('button', undefined, 'source-tile');
      card.type = 'button';
      card.dataset.sourceId = id;
      card.setAttribute('aria-label', source.title);
      const selected = repost ? repost.target?.account === account && repost.target.peer === source.id
        : media.sources.includes(id);
      card.setAttribute('aria-pressed', String(selected));
      const picture = avatar(source);
      card.append(picture, el('span', source.title, 'source-title'),
        el('small', kinds[source.kind]));
      card.onclick = () => {
        if (repost) {
          setTarget({account, peer:source.id, title:source.title});
          panel.hidePopover();
          return;
        }
        const selection = new Set(media.sources);
        const selected = selection.has(id);
        if (!selected && selection.size >= sourceLimit) {
          warning.textContent = `Можно выбрать до ${sourceLimit} источников.`;
          return;
        }
        warning.textContent = '';
        if (selected) selection.delete(id);
        else selection.add(id);
        media.sources = [...selection];
        syncSelection();
      };
      cards.push({card, id, title:source.title.toLocaleLowerCase('ru'), folderIds:source.folders ?? []});
      grid.append(card);
      if (source.avatar) photos.observe(card, picture, source.avatar, scroller);
    }
    function filter() {
      const query = search.value.trim().toLocaleLowerCase('ru');
      let matches = 0, inFolder = 0;
      for (const {card, title, folderIds} of cards) {
        const belongs = activeFolder === null || folderIds.includes(activeFolder);
        if (belongs) inFolder++;
        card.hidden = !belongs || !title.includes(query);
        if (!card.hidden) matches++;
      }
      empty.hidden = matches > 0;
      empty.textContent = complete ? (inFolder ? 'По вашему запросу ничего не найдено.' :
        activeFolder !== null ? 'В этой папке нет доступных источников.' :
          repost ? 'В аккаунте нет каналов с правом публикации.' : 'В аккаунте нет доступных чатов и каналов.')
        : (needsAllPages() ? 'Ищем в остальных источниках…' : '');
    }
    function active() { return current === loadNumber && root.isConnected; }
    function applyCatalog(snapshot) {
      const scroll = scroller.scrollTop;
      generation = snapshot.generation;
      clearTimeout(timer);
      for (const {card} of cards) photos.forget(card);
      photos.resetFailures();
      cards.length = 0;
      known.clear();
      grid.replaceChildren();
      complete = true;
      waiting = false;
      more.hidden = true;
      progress.textContent = '';
      warning.textContent = '';
      folders.show(snapshot.folders, true);
      if (!snapshot.folders.some(folder => folder.id === activeFolder)) activeFolder = null;
      for (const source of snapshot.items) append(source);
      const pending = pendingFolder;
      clearPendingFolder();
      if (snapshot.folders.some(folder => folder.id === pending)) applyFolder(pending, true);
      filter();
      syncSelection();
      scroller.scrollTop = scroll;
    }
    function loadNearEnd() {
      if (!active() || manualRetry || needsAllPages() || !scroller.clientHeight || (repost && !cards.length)) return;
      const remaining = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop;
      if (remaining <= 32 + footer.offsetHeight || (scroller.scrollTop > 0 && remaining < 160)) fetchPage();
    }
    function schedulePage(delay) {
      timer = setTimeout(() => {
        if (needsAllPages()) fetchPage();
        else loadNearEnd();
      }, delay);
    }
    function resumeAfter(delay) {
      waiting = true;
      photos.pause(delay || 1);
      waitForTelegram(current, delay, progress, () => {
        waiting = false;
        fetchPage();
      });
    }
    async function fetchPage() {
      if (!active() || busy || complete || waiting) return;
      clearTimeout(timer);
      busy = true;
      manualRetry = false;
      more.disabled = true;
      warning.textContent = '';
      progress.textContent = cards.length ? 'Загружаем следующую порцию…' : 'Загружаем чаты…';
      const currentGeneration = generation;
      try {
        const params = new URLSearchParams({account});
        if (cursor) params.set('cursor',cursor);
        if (wantFolders) params.set('folders','true');
        const page = await api('telegram/sources/page?'+params);
        if (!active() || generation !== currentGeneration) return;
        if (folders && page.folders_unavailable) {
          wantFolders = false;
          activeFolder = null;
          clearPendingFolder();
          folders.bar.hidden = true;
          folderNotice.textContent = 'Папки Telegram недоступны. Откройте выбор источников заново, чтобы повторить.';
          folderNotice.hidden = false;
        } else if (page.folders?.length) folders?.show(page.folders);
        for (const source of page.items) append(source);
        cursor = page.next;
        complete = !cursor;
        progress.textContent = complete ? '' : 'Загружено источников: '+cards.length;
        more.textContent = 'Загрузить ещё';
        more.hidden = complete;
        if (complete) {
          if (pendingFolder !== null) {
            const folder = pendingFolder;
            clearPendingFolder();
            applyFolder(folder, true);
          }
        }
        else if (page.retry_after) resumeAfter(page.retry_after);
        else if (needsAllPages()) schedulePage(1200);
        else requestAnimationFrame(loadNearEnd);
        filter();
        if (folders) syncSelection();
      } catch (err) {
        if (!active() || generation !== currentGeneration) return;
        if (err.status === 429) {
          resumeAfter(err.retryAfter);
        } else {
          if (pendingFolder !== null) {
            clearPendingFolder();
            syncSelection();
          }
          manualRetry = true;
          warning.textContent = err.message;
          progress.textContent = '';
          more.textContent = 'Повторить';
          if (err.status === 409) {
            loadNumber++;
            sourceListeners.abort();
            content.replaceChildren(action('Обновить список', load));
            showSavedSelection();
          }
        }
      } finally {
        busy = false;
        more.disabled = waiting;
      }
    }
    scroller.addEventListener('scroll', loadNearEnd, {passive:true, signal});
    const resize = new ResizeObserver(loadNearEnd);
    resize.observe(scroller);
    signal.addEventListener('abort', () => resize.disconnect(), {once:true});
    search.oninput = () => {
      filter();
      if (!waiting) {
        clearTimeout(timer);
        if (needsAllPages() && !complete) schedulePage(350);
        else requestAnimationFrame(loadNearEnd);
      }
    };
    focusCatalog(search);
    if (cached) applyCatalog(cached);
    else fetchPage();
    if (folders) {
      const poll = setInterval(async () => {
        if (!active()) { clearInterval(poll); return; }
        if (refreshing) return;
        refreshing = true;
        try {
          const snapshot = await api('telegram/sources/cached');
          if (!active()) return;
          if (snapshot?.account !== account) {
            sourceListeners.abort();
            load();
          } else if (snapshot.generation && snapshot.generation !== generation) applyCatalog(snapshot);
        } catch { /* A temporary request failure leaves the visible catalog available. */ }
        finally { refreshing = false; }
      }, 5000);
      signal.addEventListener('abort', () => clearInterval(poll), {once:true});
    }
  }

  function showSavedSelection() {
    if (repost) return;
    done.disabled = false;
    removeSelection = () => syncSelectedCards();
    syncSelectedCards();
  }

  async function load() {
    const current = ++loadNumber;
    warning.textContent = '';
    content.replaceChildren(el('p', 'Загружаем чаты…'));
    showSavedSelection();
    try {
      if (!repost) {
        const cached = await api('telegram/sources/cached');
        if (current !== loadNumber) return;
        if (cached?.generation) { showSources(cached.account, current, cached); return; }
      }
      const status = await api('telegram/status');
      if (current !== loadNumber) return;
      if (status.state !== 'connected') {
        const connect = action(status.state === 'disconnected' ? 'Подключить Telegram' : 'Продолжить вход', () => {
          panel.hidePopover();
          connectTelegram(api, () => {
            if (root.isConnected) panel.showPopover();
          });
        });
        content.replaceChildren(el('p', 'Подключите аккаунт, чтобы выбрать чаты и каналы.'), connect);
        focusCatalog(connect);
        return;
      }
      showSources(status.account, current);
    } catch (err) {
      if (current !== loadNumber) return;
      if (err.status === 429) {
        const message = el('p', '', 'source-count');
        message.setAttribute('role', 'status');
        content.replaceChildren(message);
        waitForTelegram(current, err.retryAfter, message, load);
        return;
      }
      warning.textContent = err.message;
      content.replaceChildren(action('Повторить', load));
    }
  }
  panel.onbeforetoggle = event => {
    positionListeners?.abort();
    sourceListeners?.abort();
    if (event.newState === 'open') {
      positionPanel();
      positionListeners = new AbortController();
      const options = {signal:positionListeners.signal};
      window.addEventListener('scroll', positionPanel, options);
      window.addEventListener('resize', positionPanel, options);
      window.visualViewport?.addEventListener('resize', positionPanel, options);
      load();
    } else { loadNumber++; clearTimeout(timer); updateCount(true); }
  };
  panel.ontoggle = () => updateCount();
  return root;
}
