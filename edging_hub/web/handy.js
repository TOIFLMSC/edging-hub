import {el, range} from './editor.js';
import {deviceName} from './devices.js';

const sameStroke = (a, b) => a.lower === b?.lower && a.upper === b?.upper;

export function handyPanel(api, {session, stop, onLimit, onMode, managed = false} = {}) {
  const form = el('form', undefined, 'handy-panel');
  form.setAttribute('aria-label', 'Handy');
  const connection = el('p', 'Проверяем подключение…', 'handy-connection');
  const cloudFields = el('fieldset', undefined, 'handy-cloud-fields');
  const controls = el('fieldset');
  const stopButton = el('button', 'Стоп Handy');
  const reconnectButton = el('button', 'Переподключить Handy');
  const modeButton = el('button', 'Играть вручную');
  const option = el('label', undefined, 'toggle');
  const optionName = el('span');
  const deviceTitle = el('p');
  const enable = el('input');
  const status = el('small');
  const limitHint = el('small');
  const effective = el('small');
  limitHint.hidden = effective.hidden = true;
  status.setAttribute('role', 'status');
  enable.type = 'checkbox';
  cloudFields.hidden = controls.hidden = option.hidden = stopButton.hidden = reconnectButton.hidden = true;
  reconnectButton.type = 'button';
  stopButton.type = 'button';
  modeButton.type = 'button';
  option.append(enable, optionName);
  form.append(el('h2', 'Handy'), deviceTitle, connection, reconnectButton, cloudFields, controls, limitHint, effective, status);
  deviceTitle.hidden = true;
  form.onsubmit = event => event.preventDefault();
  let data, loading, running = false, armed = false, values, pending, saving;
  let reconnectVersion = null, reconnecting = false, resumeReady = false;
  let awaitingVersion = null;
  let manual = false, stoppedInGame = false;
  const canUse = () => Boolean(data?.mock || data?.ready);
  const usesHandy = () => canUse() && (managed ? Boolean(data?.device && !manual) : enable.checked);
  const selectedName = () => data?.device ? data.device.label || deviceName(data.device.model) : 'Handy';

  function renderLimit() {
    limitHint.hidden = !data?.max_bpm;
    limitHint.textContent = data?.max_bpm ? `Предел Handy ${data.max_bpm} BPM` : '';
    onLimit?.(data?.max_bpm, data?.managed_credentials);
  }

  function announceMode() {
    const label = managed && (usesHandy() ? 'С устройством '+selectedName()
      : data?.device && !manual ? selectedName()+' не подключён' : 'Ручной режим');
    onMode?.(usesHandy(),label);
  }

  enable.onchange = announceMode;
  modeButton.onclick = () => {
    manual = !manual;
    renderMode();
    announceMode();
  };

  function renderMode() {
    const name = selectedName();
    optionName.textContent = 'Включить '+name+' в этой сессии';
    deviceTitle.hidden = !data?.managed_credentials || !session;
    deviceTitle.textContent = data?.device ? 'Выбрано: '+name : 'Выберите устройство в аккаунте';
    option.hidden = !session || managed || !canUse() || running;
    modeButton.hidden = !session || !managed || running || !data?.device;
    modeButton.textContent = manual ? 'Использовать Handy' : 'Играть вручную';
    stopButton.hidden = !running || !(armed || resumeReady);
    const stopLabel = armed ? 'Стоп Handy' : 'Отключить Handy';
    if (stopButton.textContent !== stopLabel) stopButton.textContent = stopLabel;
    const canRestore = !managed || !(armed || resumeReady || stoppedInGame);
    reconnectButton.hidden = running ? !data?.cloud || reconnectVersion === null || !canRestore
      : managed || !data?.can_reconnect;
  }

  function addCloudFields() {
    const connectionKey = el('input');
    const apiKey = el('input');
    for (const input of [connectionKey, apiKey]) {
      input.type = 'password';
      input.autocomplete = 'off';
    }
    const connectionLabel = el('label', 'Ключ подключения Handy', 'field');
    const apiLabel = el('label', 'Application ID или клиентский Bearer-токен', 'field');
    connectionLabel.append(connectionKey);
    apiLabel.append(apiKey);
    const connect = el('button', 'Подключить Handy Cloud', 'primary');
    connect.type = 'button';
    connect.onclick = async () => {
      if (!connectionKey.value.trim() || !apiKey.value.trim()) {
        connection.textContent = 'Введите оба ключа Handy';
        return;
      }
      cloudFields.disabled = true;
      connection.textContent = 'Проверяем Handy Cloud…';
      try {
        data = await api('handy/cloud', 'POST', {connection_key: connectionKey.value, api_key: apiKey.value});
        connection.textContent = data.message;
        renderLimit();
        renderMode();
        connectionKey.value = apiKey.value = '';
      } catch (err) {
        data = await api('handy').catch(() => data);
        renderLimit();
        renderMode();
        connection.textContent = err.message;
      } finally {
        cloudFields.disabled = false;
      }
    };
    cloudFields.append(connectionLabel, apiLabel, connect);
    cloudFields.hidden = false;
  }

  async function savePending() {
    status.textContent = 'Применяем ход…';
    while (pending) {
      const change = pending;
      pending = null;
      try {
        if (!sameStroke(change.stroke, data.stroke)) {
          const saved = await api('handy', 'PUT', change);
          data.stroke = saved.stroke;
        }
        if (!pending) status.textContent = `Ход ${data.stroke.lower}–${data.stroke.upper}% применён`;
      } catch (err) {
        data.stroke = null;
        if (!pending) status.textContent = err.message;
      }
    }
  }

  function saveStroke() {
    const [lower, upper] = values.stroke;
    const stroke = {lower, upper};
    if (!saving && sameStroke(stroke, data.stroke)) return;
    const binding = data.device ? {device:data.device.id, connection:data.connection_id} : {};
    pending = {stroke, ...binding, ...session?.()};
    saving ??= savePending().finally(() => { saving = null; });
  }

  function renderStroke() {
    values = {stroke: [data.stroke.lower, data.stroke.upper]};
    const limit = data.max_stroke ?? 100;
    const bounds = range(values, 'stroke', 'Ход штока', '%', 0, limit, limit, saveStroke, {minimumGap: 1});
    const scale = el('div', undefined, 'handy-scale');
    scale.setAttribute('aria-hidden', 'true');
    scale.append(el('span', '0'), el('span', String(limit)));
    controls.replaceChildren(bounds, scale, option, modeButton, stopButton);
  }

  function load() {
    if (data) return Promise.resolve();
    loading ??= readSettings().catch(err => {connection.textContent = err.message;})
      .finally(() => { loading = null; });
    return loading;
  }

  async function readSettings() {
    const first = !data;
    data = await api('handy');
    renderStroke();
    controls.hidden = false;
    renderLimit();
    connection.textContent = data.message ?? (data.mock ? 'Тестовое устройство' : 'Устройство не подключено');
    if (first && !session && data.cloud && !data.managed_credentials) addCloudFields();
    renderMode();
    announceMode();
  }

  async function startOptions() {
    if (!managed) return usesHandy() ? {handy:true,...confirmedOptions()} : {};
    if (manual) return {};
    await loading;
    const previous = data;
    if (previous?.device) confirmedOptions();
    await readSettings();
    if (previous && previous.device?.id !== data.device?.id) {
      throw Error('Выбранное устройство изменилось. Проверьте его перед стартом.');
    }
    if (!data.device) return {};
    if (!data.ready) throw Error('Handy недоступен. Подключите его в «Устройствах» или начните вручную.');
    if (previous?.device) {
      if (!sameStroke(previous.stroke,data.stroke)) {
        throw Error('Границы Handy изменились. Проверьте их перед стартом.');
      }
      if (previous.connection_id!==data.connection_id) {
        throw Error('Подключение Handy изменилось. Проверьте его перед стартом.');
      }
    }
    return {handy:true,...confirmedOptions()};
  }

  async function reconnect(scope) {
    const expected = data?.device?.id;
    const latest = scope.game && expected ? await api('handy') : data;
    if (latest?.device?.id !== expected) throw Error('Выбранное устройство изменилось');
    const binding = expected ? {device:expected, connection:latest.connection_id} : {};
    return api('handy/cloud/reconnect', 'POST', {...scope, ...binding});
  }

  reconnectButton.onclick = async () => {
    if (reconnecting || (running && reconnectVersion === null)) return;
    const scope = running ? {...session(), version: reconnectVersion} : {};
    reconnecting = true;
    reconnectButton.disabled = controls.disabled = cloudFields.disabled = true;
    connection.textContent = 'Проверяем Handy Cloud…';
    status.textContent = '';
    try {
      await saving;
      let succeeded = true;
      const current = await reconnect(scope).catch(err => {
        succeeded = false;
        if (scope.game) status.textContent = err.message;
        connection.textContent = err.message;
        return api('handy').catch(() => null);
      });
      if (!current) return;
      data = current;
      renderStroke();
      enable.checked = false;
      // HTTP can finish before the game socket supplies the new resume binding.
      if (scope.game && succeeded && scope.version === reconnectVersion) awaitingVersion = scope.version;
      if (data.ready && (!scope.game || resumeReady)) connection.textContent = data.message;
      renderLimit();
      renderMode();
      announceMode();
    } finally {
      reconnecting = false;
      reconnectButton.disabled = controls.disabled = cloudFields.disabled = false;
    }
  };

  stopButton.onclick = async () => {
    stopButton.disabled = true;
    try {
      await stop();
      resumeReady = false;
      stoppedInGame = true;
      renderMode();
      status.textContent = data?.cloud ? '' : 'Handy остановлен';
    } catch (err) {
      status.textContent = err.message;
    } finally {
      stopButton.disabled = false;
    }
  };

  function confirmedOptions() {
    if (!data?.stroke || controls.querySelector('input[type="number"]:invalid')) {
      throw Error('Handy не получил выбранный ход. Исправьте границы перед стартом.');
    }
    return {handy_stroke:data.stroke, handy_connection:data.connection_id};
  }

  return {form, load, confirmedOptions, pendingSave: () => saving,
    reconnectPending: () => reconnecting || awaitingVersion !== null,
    startOptions, usesHandy, expectsDevice: () => managed && Boolean(data?.device && !manual),
    updateGame(isRunning, isArmed, message, reach, version, canResume) {
      running = isRunning;
      armed = isArmed;
      reconnectVersion = version;
      if (version !== awaitingVersion) awaitingVersion = null;
      resumeReady = canResume;
      if (!running) stoppedInGame = false;
      if (!reconnecting && data?.cloud && message && connection.textContent !== message) {
        connection.textContent = message;
      }
      const text=reach ? `Ход при текущем темпе ${reach.lower}–${reach.upper}%` : '';
      if (effective.textContent!==text) {
        effective.textContent=text;
        effective.hidden=!text;
      }
      renderMode();
    }};
}
