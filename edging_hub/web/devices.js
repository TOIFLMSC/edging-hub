import {el, range} from './editor.js';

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
  let state;

  function caption(device) {
    const name = device.label || deviceName(device.model);
    const duplicates = state.devices.filter(item => (item.label || deviceName(item.model)) === name);
    return duplicates.length > 1 ? name+' · '+device.id.slice(0,6) : name;
  }

  async function refresh(focus) {
    try {
      state = await api('devices');
      render();
      if (focus) grid.querySelector(`[data-device="${focus}"]`)?.focus();
      status.textContent = state.application_configured ? '' : 'Ключ приложения Handy не настроен на сервере';
    } catch (error) {
      status.textContent = error.message;
    }
  }

  function pickType() {
    const dialog = accountDialog(panel, 'Добавить устройство');
    const handy = button('Handy', true);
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
    dialog.append(actions(handy, cancel));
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
    add.disabled = !state.application_configured;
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
    grid.replaceChildren(...tiles, add);
  }

  refresh();
  return panel;
}
