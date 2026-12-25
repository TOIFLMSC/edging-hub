import {el} from './editor.js';

const deliveryHints = {
  app:'Откройте служебный чат «Telegram» в аккаунте этого номера на устройстве, где уже выполнен вход. Проверьте также архив.',
  sms:'Проверьте SMS на телефоне с указанным номером.',
  sms_word:'Введите слово из SMS на указанном номере.',
  sms_phrase:'Введите фразу из SMS на указанном номере.',
  email:'Проверьте почту, привязанную для входа в Telegram, включая папку «Спам».',
  call:'Ответьте на звонок Telegram и введите продиктованный код.',
  missed_call:'Код — последние цифры номера пропущенного звонка Telegram.',
  flash_call:'Введите номер входящего звонка Telegram.',
  fragment:'Проверьте код на Fragment для своего анонимного номера.',
  firebase:'Telegram запросил доставку SMS через официальное мобильное приложение. Этот способ недоступен в локальном сервисе.',
  setup_email:'Telegram требует сначала настроить почту для входа. Откройте официальный мобильный Telegram.',
  unknown:'Telegram запросил способ подтверждения, который эта версия приложения пока не поддерживает.',
};
const nextLabels = {sms:'SMS',call:'звонок',missed_call:'пропущенный звонок',flash_call:'звонок',fragment:'Fragment'};

function internationalPhone(value) {
  const compact = value.replace(/[()\s-]/g,'');
  const match = /^\+?([1-9][0-9]{4,14})$/.exec(compact);
  return match ? '+' + match[1] : '';
}

export function action(text, handler) {
  const button = el('button', text);
  button.type = 'button';
  button.onclick = handler;
  return button;
}

export async function connectTelegram(api, refresh) {
  const dialog = el('dialog', undefined, 'telegram-login');
  dialog.setAttribute('aria-label', 'Вход в Telegram');
  const form = el('form');
  form.autocomplete = 'off';
  const close = action('Закрыть', () => dialog.close());
  const error = el('p', '', 'range-error');
  error.setAttribute('role', 'alert');
  dialog.append(el('h2', 'Вход в Telegram'), form);
  document.body.append(dialog);
  let busy = false;
  let timer, updateResend = () => {};
  let qrTimer, view = 0;
  dialog.oncancel = event => { if (busy) event.preventDefault(); };
  dialog.onclose = () => { clearInterval(timer); clearTimeout(qrTimer); form.reset(); dialog.remove(); refresh(); };

  function render(status, manual = false) {
    const current = ++view;
    clearTimeout(qrTimer);
    const {state, delivery, next_delivery:next} = status;
    clearInterval(timer);
    updateResend = () => {};
    form.replaceChildren();
    error.textContent = '';
    function field(title, name, type, autocomplete = 'off') {
      const label = el('label', undefined, 'field');
      const input = el('input');
      Object.assign(input, {name, type, required:true, autocomplete});
      label.append(el('span', title), input);
      form.append(label);
      return input;
    }
    const saved = state === 'disconnected' && status.saved_app;
    const useSaved = saved && !manual;
    let endpoint, submitText;
    if (state === 'qr') {
      const image = el('img', undefined, 'telegram-login-qr');
      image.alt = 'QR-код для входа в Telegram';
      if (status.image) image.src = status.image;
      form.append(el('p','На телефоне откройте Telegram → Настройки → Устройства → Подключить устройство. Отсканируйте QR-код и подтвердите вход.'), image);
      async function poll() {
        if (!dialog.open || view !== current || busy) return;
        try {
          const next = await api('telegram/login/qr/poll','POST',{});
          if (!dialog.open || view !== current || busy) return;
          if (next.state === 'connected') dialog.close();
          else if (next.state !== 'qr') render(next);
          else {
            if (image.src !== next.image) image.src = next.image;
            qrTimer = setTimeout(poll,1500);
          }
        } catch (err) {
          if (!dialog.open || view !== current || busy) return;
          image.removeAttribute('src');
          error.textContent = err.message;
          const retry = action('Обновить QR-код', () => { retry.remove(); error.textContent=''; poll(); });
          form.append(retry);
        }
      }
      qrTimer = setTimeout(poll,status.image ? 1500 : 0);
    } else if (state === 'code') {
      if (status.phone_last4) form.append(el('p','Номер в запросе: …'+status.phone_last4+' · цифр: '+status.phone_digits));
      form.append(el('p',deliveryHints[delivery] || 'Введите код подтверждения для указанного номера.'));
      if (!['firebase','setup_email','unknown'].includes(delivery)) {
        const input = field('Код подтверждения', 'code', 'text', 'one-time-code');
        if (!['sms_word','sms_phrase'].includes(delivery)) input.inputMode = 'numeric';
      }
      endpoint = 'code';
      submitText = 'Подтвердить код';
    } else if (state === 'password') {
      field('Пароль двухэтапной аутентификации', 'password', 'password');
      endpoint = 'password';
      submitText = 'Войти';
    } else if (useSaved) {
      form.append(el('p','Данные приложения Telegram сохранены. Откройте QR-код и отсканируйте его телефоном.'));
    } else {
      const guide = el('p');
      const link = el('a', 'my.telegram.org');
      Object.assign(link, {href:'https://my.telegram.org/apps', target:'_blank', rel:'noreferrer'});
      guide.append('Введите данные приложения с ', link, ' и номер своего аккаунта.');
      form.append(guide);
      field('API ID', 'api_id', 'number').min = '1';
      field('API hash', 'api_hash', 'password');
      const phone = field('Номер телефона', 'phone', 'tel', 'tel');
      phone.placeholder = '+7…';
      const preview = el('p');
      phone.oninput = () => {
        const number = internationalPhone(phone.value);
        phone.setCustomValidity(phone.value && !number ? 'Введите номер с кодом страны, например +7…' : '');
        preview.textContent = number ? 'Номер для Telegram: '+number : '';
      };
      form.append(preview);
      endpoint = 'start';
      submitText = 'Получить код';
    }
    const submit = el('button', submitText, 'primary');
    submit.type = 'submit';
    const controls = el('div', undefined, 'actions');
    if (form.querySelector('input')) controls.append(submit);
    controls.append(close);
    if (state === 'disconnected' || state === 'code') {
      const qr = action('Войти по QR-коду', () => {
        const data = {};
        if (state === 'disconnected' && !useSaved) {
          const {api_id,api_hash} = form.elements;
          if (!api_id.reportValidity() || !api_hash.reportValidity()) return;
          data.app = {api_id:Number(api_id.value),api_hash:api_hash.value};
        }
        send('login/qr',data);
      });
      if (useSaved) {
        qr.classList.add('primary');
        controls.prepend(qr);
        controls.append(action('Ввести данные вручную', () => render(status, true)));
      } else {
        controls.append(qr);
        if (saved) controls.append(action('Вернуться к сохранённым данным', () => render(status)));
      }
    }
    if (state === 'code' && next) {
      const retry = action('', () => send('login/resend', {}));
      const until = Date.now() + (status.retry_after || 0)*1000;
      updateResend = () => {
        const seconds = Math.max(0, Math.ceil((until-Date.now())/1000));
        retry.disabled = busy || seconds > 0;
        retry.textContent = 'Запросить ещё раз · ' + (nextLabels[next] || next) + (seconds ? ' через '+seconds+' с' : '');
        if (!seconds) clearInterval(timer);
      };
      timer = setInterval(updateResend, 500);
      updateResend();
      controls.append(retry);
    } else if (state === 'code' && delivery) {
      form.append(el('p','Telegram не предложил повторную отправку для этой попытки.'));
    }
    if (state === 'code' || state === 'password' || state === 'qr') {
      controls.append(action('Начать заново', () => send('logout', {})));
    }
    form.append(error, controls);
    async function send(path, data) {
      if (busy) return;
      busy = true;
      for (const control of form.elements) control.disabled = true;
      error.textContent = '';
      try {
        const result = await api('telegram/' + path, 'POST', data);
        if (result.state === 'connected') dialog.close();
        else render(result);
      } catch (err) {
        // Expired codes can return the service to the first step.
        const status = await api('telegram/status').catch(() => null);
        if (status?.state === 'connected') dialog.close();
        else if (status && (status.state !== state || state === 'qr' || path === 'login/resend')) render(status);
        error.textContent = err.message;
      } finally {
        busy = false;
        for (const control of form.elements) control.disabled = false;
        updateResend();
      }
    }
    form.onsubmit = event => {
      event.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      if (endpoint === 'start') {
        data.api_id = Number(data.api_id);
        data.phone = internationalPhone(data.phone);
      }
      send('login/' + endpoint, data);
    };
    (form.querySelector('input') || (useSaved && controls.firstElementChild) || close).focus();
  }
  form.append(el('p','Проверяем состояние входа…'), close);
  dialog.showModal();
  try {
    const latest = await api('telegram/status');
    if (!dialog.open) return;
    if (latest.state === 'connected') dialog.close();
    else render(latest);
  } catch (err) {
    if (dialog.open) {
      error.textContent = err.message;
      form.replaceChildren(error, close);
    }
  }
}

export function telegramSettings(api) {
  const card = el('section', undefined, 'card telegram-account');
  card.setAttribute('aria-label', 'Аккаунт Telegram');
  const content = el('div');
  const message = el('p', '', 'range-error');
  message.setAttribute('role', 'alert');
  card.append(el('h2', 'Telegram'), content, message);
  async function refresh() {
    message.textContent = '';
    content.textContent = 'Проверяем подключение…';
    try {
      const status = await api('telegram/status');
      const connected = status.state === 'connected';
      const label = connected ? 'Telegram подключён' : 'Telegram не подключён';
      content.replaceChildren(el('p', label));
      if (connected) {
        content.append(el('small', 'Аккаунт ' + status.account), action('Отключить аккаунт', async event => {
          if (!window.confirm('Отключить этот аккаунт Telegram на данном ПК?')) return;
          const button = event.currentTarget;
          button.disabled = true;
          try { await api('telegram/logout', 'POST', {}); await refresh(); }
          catch (err) { message.textContent = err.message; }
          finally { button.disabled = false; }
        }));
      } else {
        const title = status.state === 'disconnected' ? 'Подключить Telegram' : 'Продолжить вход';
        content.append(action(title, () => connectTelegram(api, refresh)));
      }
    } catch (err) {
      message.textContent = err.message;
      content.replaceChildren(action('Повторить', refresh));
    }
  }
  refresh();
  return card;
}
