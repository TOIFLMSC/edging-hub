import {el, range} from './editor.js';
import {civetDevice} from './civet-device.js';

export function deviceName(model) {
  if (model === 'H01') return 'Handy 1';
  if (model === 'H02_pro' || model === 'H02P') return 'Handy 2 Pro';
  if (['H02','H02_1','H02_std'].includes(model)) return 'Handy 2';
  return 'Handy';
}

function icon(model) {
  const body = el('span', undefined, 'device-icon');
  body.dataset.model = model ?? '';
  body.setAttribute('aria-hidden', 'true');
  body.append(el('i'), el('b'));
  return body;
}

export function deviceCatalog(api, {button, actions, accountDialog, editDialog, field}) {
  const panel = el('section', undefined, 'card account-card');
  const grid = el('div', undefined, 'device-grid');
  const status = el('p', 'Загружаем устройства…', 'account-note');
  status.setAttribute('role', 'status');
  panel.append(el('h2', 'Устройства'), grid, status);
  let state, sensorTile, pending=false;
  const sensorState={connected:'Подключён',connecting:'Подключаем…',disconnected:'Не подключён',
    error:'Не подключён',lost:'Связь потеряна'};
  const feedback=el('small');
  feedback.setAttribute('role','status');
  let detail='';
  function paintSensor() {
    if (!sensorTile) return;
    const connected=civetDevice.state==='connected';
    sensorTile.classList.toggle('selected',connected);
    sensorTile.querySelector('small').textContent=sensorState[civetDevice.state];
    sensorTile.querySelector('span:last-child').textContent=connected?'Для игры':'Bluetooth';
  }
  const unsubscribe=civetDevice.subscribe(({message})=>{
    detail=message;
    paintSensor();
    if (state?.civet?.saved && !pending && !civetDevice.remembered && civetDevice.state==='disconnected')
      void refresh();
  });
  let watching, recheck, updateDialog;
  panel.dispose=()=>{
    clearTimeout(recheck);
    unsubscribe();
    watching?.();
    if (pending && civetDevice.state==='connecting') civetDevice.disconnect();
  };

  function caption(device) {
    const name = device.label || deviceName(device.model);
    const duplicates = state.devices.filter(item => (item.label || deviceName(item.model)) === name);
    return duplicates.length > 1 ? name+' · '+device.id.slice(0,6) : name;
  }

  async function refresh(focus) {
    try {
      state = await api('devices');
      if (!panel.isConnected) return;
      render();
      updateDialog?.();
      if (focus) grid.querySelector(`[data-device="${focus}"]`)?.focus();
      status.textContent = state.application_configured || state.civet ? '' : 'Ключ приложения Handy не настроен на сервере';
      if (state.active && state.civet) {
        status.textContent='Устройства можно изменить после завершения игры и проверки остановки.';
        clearTimeout(recheck);
        recheck=setTimeout(()=>refresh(),5000);
      }
    } catch (error) {
      status.textContent = error.message;
    }
  }

  async function changeSensor(dialog,operation) {
    if (pending || state.active) return;
    pending=true;
    const buttons=Array.from(dialog.querySelectorAll('button:enabled'));
    buttons.forEach(b=>{b.disabled=true;});
    const pairing=operation==='pair';
    feedback.textContent=pairing?'Выберите Civet в окне Bluetooth…':'Сохраняем…';
    let connected=false;
    try {
      if (pairing) {
        connected=await civetDevice.connect();
        if (!connected) throw Error(detail || 'Не удалось подключить Civet');
      }
      if (!dialog.isConnected) {
        if (connected) civetDevice.disconnect();
        return;
      }
      if (operation==='remove') {
        await api('devices/civet','DELETE',{});
        civetDevice.forget();
      } else {
        await api('devices/civet','PUT',{enabled:pairing});
        if (!pairing) civetDevice.disconnect();
      }
      dialog.close();
      await refresh(operation==='remove'?'add':'civet');
    } catch (error) {
      if (connected) civetDevice.disconnect();
      feedback.textContent=error.message;
      buttons.forEach(b=>{b.disabled=false;});
      dialog.querySelector('[data-pair-civet]')?.focus();
    } finally {
      pending=false;
    }
  }

  function openSensor() {
    const dialog=accountDialog(panel,'DG-LAB Civet');
    const connection=el('p');
    const toggle=button('');
    toggle.dataset.pairCivet='';
    const remove=button('Удалить устройство'), done=button('Готово');
    const watch=civetDevice.subscribe(({state:link,message})=>{
      const online=link==='connected';
      connection.textContent=online?'Подключён в этом браузере. Доступен для игр и диагностики.':
        message || 'Включите режим сопряжения на Civet и выберите его в окне Bluetooth.';
      toggle.textContent=online?'Отключить Civet':'Подключить Civet';
      toggle.disabled=remove.disabled=state.active || pending || link==='connecting';
    });
    toggle.onclick=()=>changeSensor(dialog,civetDevice.state==='connected'?'disconnect':'pair');
    remove.onclick=()=>{
      const confirm=accountDialog(panel,'Удалить Civet?');
      const yes=button('Удалить',true),no=button('Отмена');
      yes.onclick=()=>{confirm.close();return changeSensor(dialog,'remove');};
      no.onclick=()=>confirm.close();
      confirm.append(el('p','Датчик отключится, его привязка к аккаунту будет удалена.'),actions(no,yes));
      confirm.showModal();
    };
    done.onclick=()=>dialog.close();
    feedback.textContent='';
    dialog.append(connection,actions(toggle,remove,done),feedback);
    dialog.oncancel=e=>{if(pending)e.preventDefault();};
    watching=watch;
    updateDialog=()=>{
      toggle.disabled=remove.disabled=state.active || pending || civetDevice.state==='connecting';
    };
    dialog.addEventListener('close',()=>{
      watch();
      updateDialog=watching=null;
    },{once:true});
    dialog.showModal();
  }

  function pickType() {
    const dialog = accountDialog(panel, 'Добавить устройство');
    const handy = button('Handy');
    handy.disabled=!state.application_configured;
    handy.setAttribute('aria-label','Handy');
    handy.append(el('small',state.application_configured?'Ключ подключения':'Нет ключа приложения'));
    const choices=el('div',undefined,'device-types');
    choices.append(handy);
    if (state.civet) {
      const sensor=button('Civet');
      sensor.dataset.pairCivet='';
      sensor.setAttribute('aria-label','Civet');
      sensor.append(el('small',state.civet.saved?'Уже добавлен':'Bluetooth'));
      sensor.disabled=state.active || state.civet.saved;
      sensor.onclick=()=>changeSensor(dialog,'pair');
      choices.append(sensor);
    }
    const cancel = button('Отмена');
    handy.onclick = () => {
      dialog.close();
      editDialog(panel, 'Добавить Handy', 'Добавить', [
        field('Ключ подключения', 'connection_key', {type:'password', autocomplete:'off', maxLength:64}),
      ], async ({connection_key}) => {
        const device = await api('devices/handy', 'POST', {connection_key});
        return async () => {
          await refresh(device.id);
          const added = state?.devices.find(item => item.id === device.id);
          if (added) open(added);
        };
      });
    };
    cancel.onclick = () => dialog.close();
    dialog.oncancel=e=>{if(pending)e.preventDefault();};
    feedback.textContent='';
    dialog.append(choices, feedback, actions(cancel));
    dialog.showModal();
  }

  function open(device) {
    const dialog = accountDialog(panel, caption(device));
    const feedback = el('p', '', 'account-note');
    feedback.setAttribute('role', 'status');
    const values = {stroke:[device.stroke.lower, device.stroke.upper]};
    const bpm = Object.assign(el('input'), {
      type:'number', required:true, min:1, max:Math.max(device.max_bpm, device.limit_bpm ?? 480), value:device.max_bpm
    });
    const label = el('label', 'Максимальный BPM', 'account-field');
    label.append(bpm);
    const name = Object.assign(el('input'), {type:'text', maxLength:60, value:device.label});
    const nameField = el('label', 'Название устройства', 'account-field');
    nameField.append(name);
    const canConnect = state.application_configured;
    const select = button(canConnect
      ? device.ready ? 'Отключить Handy' : device.selected ? 'Подключить Handy' : 'Подключить для игры'
      : device.selected ? 'Выбрано для игры' : 'Выбрать для игры', !device.ready);
    const unselect = button('Снять выбор');
    unselect.hidden = !device.selected || device.ready;
    unselect.disabled = state.active;
    const remove = button('Удалить устройство');
    const done = button('Готово');
    const controls = el('fieldset');
    const locked = device.selected && state.active;
    const connectionLocked = state.active || (!canConnect && device.selected);
    let saved = device, pending, saving, failure, failed = {}, refreshOnClose = true;

    async function apply() {
      while (pending) {
        const edit = pending;
        pending = null;
        try {
          saved = await api(`devices/${device.id}`, 'PATCH', edit);
          for (const field of Object.keys(edit)) delete failed[field];
          if (!Object.keys(failed).length) failure = null;
          feedback.textContent = failure?.message ?? 'Настройки сохранены';
        } catch (error) {
          failed = {...failed,...edit};
          failure = error;
          feedback.textContent = error.message;
        }
      }
    }

    function enqueue(edit) {
      if (locked) return;
      if (!saving) {
        if (edit.stroke?.lower === saved.stroke.lower && edit.stroke.upper === saved.stroke.upper) {
          delete edit.stroke;
          delete failed.stroke;
        }
        if (edit.max_bpm === saved.max_bpm) {
          delete edit.max_bpm;
          delete failed.max_bpm;
        }
        if (edit.label === saved.label) {
          delete edit.label;
          delete failed.label;
        }
        if (!Object.keys(failed).length && failure) {
          failure = null;
          feedback.textContent = '';
        }
      }
      if (!Object.keys(edit).length) return;
      pending = {...pending,...edit};
      saving ??= apply().finally(() => { saving = null; });
    }

    async function action(handler, requireSaved = true) {
      if (requireSaved && !locked) {
        const invalid = controls.querySelector('input:invalid');
        if (invalid) {
          invalid.reportValidity();
          return;
        }
        if (failure && !saving) enqueue({...failed});
      }
      controls.disabled = select.disabled = unselect.disabled = remove.disabled = done.disabled = true;
      try {
        await saving;
        if (requireSaved && failure) throw failure;
        await handler();
      } catch (error) {
        feedback.textContent = error.message;
      } finally {
        controls.disabled = remove.disabled = locked;
        select.disabled = connectionLocked;
        unselect.disabled = state.active;
        done.disabled = false;
      }
    }

    select.disabled = connectionLocked;
    remove.disabled = controls.disabled = locked;
    function changeConnection(operation) {
      return action(async () => {
        if (operation === 'connect') feedback.textContent = 'Проверяем подключение…';
        if (operation === 'disconnect') feedback.textContent = 'Отключаем Handy…';
        await api(`devices/${device.id}/${operation}`, 'POST', {});
        refreshOnClose = false;
        dialog.close();
        await refresh(device.id);
      });
    }
    select.onclick = () => {
      if (canConnect) {
        return changeConnection(device.ready ? 'disconnect' : 'connect');
      }
      return changeConnection('select');
    };
    unselect.onclick = () => changeConnection('disconnect');
    remove.onclick = () => {
      const confirm = accountDialog(panel, 'Удалить устройство?');
      const yes = button('Удалить', true), no = button('Отмена');
      yes.onclick = () => action(async () => {
        yes.disabled = true;
        try {
          await api(`devices/${device.id}`, 'DELETE', {});
          refreshOnClose = false;
          confirm.close();
          dialog.close();
          await refresh('add');
        } catch (error) {
          confirm.close();
          throw error;
        }
      }, false);
      no.onclick = () => confirm.close();
      confirm.append(el('p', caption(saved)), actions(no, yes));
      confirm.showModal();
    };
    done.onclick = () => action(() => dialog.close());
    bpm.onchange = () => {
      if (bpm.validity.valid) enqueue({max_bpm:bpm.valueAsNumber});
    };
    name.onchange = () => enqueue({label:name.value.trim()});
    const bounds = range(values, 'stroke', 'Ход штока', '%', 0, 100, 100, () => {
      const [lower, upper] = values.stroke;
      enqueue({stroke:{lower,upper}});
    }, {minimumGap:1});
    controls.append(nameField, bounds, label);
    if (device.limit_bpm) controls.append(el('small', `Предел Edging Hub для устройства — ${device.limit_bpm} BPM`));
    dialog.append(el('p', device.ready ? 'Подключён' : 'Не подключён', 'account-note'),
      controls, actions(select, unselect, remove, done), feedback);
    if (locked) dialog.append(el('small', 'Активное устройство можно настраивать на экране игры'));
    dialog.addEventListener('close', async () => {
      await saving;
      if (refreshOnClose) await refresh(device.id);
    });
    dialog.addEventListener('cancel', event => {
      if (saving) event.preventDefault();
    });
    dialog.showModal();
  }

  function render() {
    const add = button('');
    add.className = 'device-tile device-add';
    add.dataset.device = 'add';
    add.disabled = !state.application_configured && !state.civet;
    add.append(el('span', '+'), el('strong', 'Добавить устройство'));
    add.onclick = pickType;
    const tiles = state.devices.map(device => {
      const tile = button('');
      tile.className = 'device-tile';
      tile.dataset.device = device.id;
      tile.classList.toggle('selected', device.selected);
      tile.append(icon(device.model), el('strong', caption(device)),
        ...(device.label ? [el('small', deviceName(device.model))] : []),
        el('small', device.ready ? 'Подключён' : 'Не подключён'),
        el('span', device.selected ? 'Для игры' : ''));
      tile.onclick = () => open(device);
      return tile;
    });
    sensorTile=null;
    if (state.civet?.saved) {
      sensorTile=button('');
      sensorTile.className='device-tile';
      sensorTile.dataset.device='civet';
      sensorTile.append(icon('Civet'),el('strong','DG-LAB Civet'),el('small'),el('span'));
      sensorTile.onclick=openSensor;
      paintSensor();
      tiles.push(sensorTile);
    }
    grid.replaceChildren(...tiles, add);
  }

  refresh();
  return panel;
}
