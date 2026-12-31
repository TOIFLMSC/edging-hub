import {el} from './editor.js';
import {deviceCatalog} from './devices.js';

let dialogSequence = 0;

function button(text, primary = false) {
  const node = el('button', text, primary ? 'primary' : '');
  node.type = 'button';
  return node;
}

function actions(...nodes) {
  const bar = el('div', undefined, 'actions');
  bar.append(...nodes);
  return bar;
}

function field(label, name, attributes) {
  const node = el('label', label, 'account-field');
  node.append(Object.assign(el('input'), {name, required: true, ...attributes}));
  return node;
}

const username = attributes => field('Логин', 'username', {
  autocomplete: 'username', autocapitalize: 'none', spellcheck: false, maxLength: 50, ...attributes
});
const currentPassword = (label, name) => field(label, name, {
  type: 'password', autocomplete: 'current-password', maxLength: 128
});
const newPassword = () => field('Новый пароль', 'password', {
  type: 'password', autocomplete: 'new-password', minLength: 12, maxLength: 128, title: 'От 12 до 128 символов'
});
const codeField = () => field('Одноразовый код', 'code', {
  type: 'password', autocomplete: 'off', maxLength: 64
});

function formError() {
  const error = el('p', undefined, 'range-error');
  error.setAttribute('role', 'alert');
  return error;
}

function submitForm(form, controls, error, action) {
  let pending = false;
  form.onsubmit = async event => {
    event.preventDefault();
    if (pending) return;
    const values = Object.fromEntries(new FormData(form));
    pending = controls.disabled = true;
    error.textContent = '';
    try {
      await action(values);
      form.reset();
    } catch (err) {
      if (form.isConnected) error.textContent = err.message;
    } finally {
      pending = controls.disabled = false;
    }
  };
  return () => pending;
}

function gateCard(root, title, text) {
  const card = el('section', undefined, 'card');
  const heading = el('h1', title);
  heading.tabIndex = -1;
  card.append(heading, el('p', text));
  root.replaceChildren(el('div', 'edging', 'brand'), card);
  root.firstElementChild.append(el('span', '_hub'));
  document.title = title + ' · Edging Hub';
  root.hidden = false;
  return card;
}

export function showGateStatus(root, title, text, retry) {
  const card = gateCard(root, title, text);
  if (retry) {
    const reload = button('Повторить', true);
    reload.onclick = retry;
    card.append(reload);
    reload.focus();
  } else {
    card.querySelector('p').setAttribute('role', 'status');
  }
}

export function showSignIn(root, {setupRequired, api, onSignIn, notice = ''}) {
  function render(activate, ownerSetup = false) {
    const title = ownerSetup ? 'Первый вход Admin' : activate ? 'Вход по коду' : 'Вход в Edging Hub';
    const text = ownerSetup ? 'Возьмите одноразовый код из файла admin-setup.code в папке данных установки и задайте пароль.'
      : 'Введите данные, которые вы получили у администратора.';
    const card = gateCard(root, title, text);
    if (notice) {
      const note = el('p', notice, 'account-note');
      note.setAttribute('role', 'status');
      card.append(note);
    }
    const form = el('form');
    const fields = el('fieldset');
    const error = formError();
    const submit = button(activate ? 'Задать пароль' : 'Войти', true);
    const switchMode = button(activate ? 'Вход с паролем' : 'Войти по коду');
    submit.type = 'submit';
    if (!ownerSetup) fields.append(username());
    fields.append(...(activate ? [codeField(), newPassword()] : [currentPassword('Пароль', 'password')]), error, submit);
    fields.append(switchMode);
    form.append(fields);
    card.append(form);
    switchMode.onclick = () => {
      form.reset();
      render(!activate);
    };
    submitForm(form, fields, error, async values => {
      const details = ownerSetup ? {...values, username: 'admin'} : values;
      const account = await api(activate ? 'auth/activate' : 'auth/login', 'POST', details);
      form.reset();
      if (form.isConnected) onSignIn(account);
    });
    fields.querySelector('input').focus({preventScroll: true});
  }
  render(setupRequired, setupRequired);
}

function accountDialog(parent, title) {
  const dialog = el('dialog', undefined, 'account-dialog');
  const heading = el('h2', title);
  heading.id = 'account-dialog-title-'+(++dialogSequence);
  dialog.setAttribute('aria-labelledby', heading.id);
  dialog.append(heading);
  dialog.addEventListener('close', () => dialog.remove());
  parent.append(dialog);
  return dialog;
}

function editDialog(parent, title, label, content, action) {
  const dialog = accountDialog(parent, title);
  const form = el('form');
  const controls = el('fieldset');
  const submit = button(label, true);
  const cancel = button('Отмена');
  const error = formError();
  submit.type = 'submit';
  cancel.onclick = () => dialog.close();
  controls.append(...content, error, actions(submit, cancel));
  form.append(controls);
  dialog.append(form);
  const pending = submitForm(form, controls, error, async values => {
    const after = await action(values);
    if (dialog.isConnected) {
      dialog.close();
      dialog.remove();
      after?.();
    }
  });
  dialog.addEventListener('cancel', event => {
    if (pending()) event.preventDefault();
  });
  dialog.showModal();
}

function showCode(parent, user, code) {
  const modal = accountDialog(parent, 'Одноразовый код');
  const label = el('p', 'Логин: ' + user);
  const value = Object.assign(el('input', undefined, 'account-code'), {
    value: code, readOnly: true, autocomplete: 'off'
  });
  value.setAttribute('aria-label', 'Одноразовый код');
  const copy = button('Скопировать', true);
  const done = button('Готово');
  const note = el('small');
  note.setAttribute('role', 'status');
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(code);
      note.textContent = 'Код скопирован';
    } catch {
      value.select();
      note.textContent = 'Код выделен для копирования';
    }
  };
  done.onclick = () => modal.close();
  modal.append(label, el('p', 'Передайте код пользователю. С ним можно один раз задать пароль.'),
    value, actions(copy, done), note);
  modal.showModal();
}

export function accountPage(main, account, api, heading, logout) {
  const exit = button('Выйти');
  exit.onclick = () => logout();
  heading('Мой аккаунт', exit);
  const card = el('section', undefined, 'card account-card');
  const message = el('p', undefined, 'account-note');
  message.setAttribute('role', 'status');
  const change = button('Сменить пароль');
  change.onclick = () => editDialog(main, 'Смена пароля', 'Сохранить',
    [currentPassword('Текущий пароль', 'current'), newPassword()], async values => {
      await api('auth/password', 'POST', values);
      return () => { message.textContent = 'Пароль изменён'; };
    });
  card.append(el('h2', account.username), el('p', account.admin ? 'Администратор' : 'Личный аккаунт'), change, message);
  const devices=deviceCatalog(api, {button, actions, accountDialog, editDialog, field});
  main.append(card, devices);
  return devices.dispose;
}

export function usersPage(main, accounts, api, heading) {
  const add = button('Добавить аккаунт');
  heading('Пользователи', add);
  const card = el('section', undefined, 'card account-card');
  const rows = el('div');
  const note = el('p', undefined, 'account-note');
  note.setAttribute('role', 'status');
  card.append(el('h2', 'Аккаунты'), rows, note);
  main.append(card);

  add.onclick = () => editDialog(main, 'Новый аккаунт', 'Создать аккаунт', [
    username({autocomplete: 'off', maxLength: 32, minLength: 3})
  ], async values => {
    const {account, code} = await api('auth/users', 'POST', values);
    return () => {
      accounts = [...accounts, account];
      render();
      showCode(main, account.username, code);
    };
  });

  function render() {
    rows.replaceChildren();
    accounts.forEach(user => {
      const row = el('div', undefined, 'account-person');
      const text = el('div');
      const role = user.admin ? 'Администратор' : 'Участник';
      const state = !user.enabled ? 'Доступ отключён' : user.activated ? 'Активен' : 'Ожидает активации';
      text.append(el('b', user.username), el('small', role + ' · ' + state));
      row.append(text);
      if (!user.admin) {
        const path = 'auth/users/' + encodeURIComponent(user.username) + '/';
        const reset = button('Сбросить пароль');
        reset.disabled = !user.enabled;
        reset.onclick = () => editDialog(main, 'Сброс пароля · ' + user.username, 'Сбросить пароль', [
          el('p', 'Текущий пароль и сеансы входа будут сброшены. Пользователь задаст новый пароль по одноразовому коду.')
        ], async () => {
          const {code} = await api(path + 'reset', 'POST', {});
          return () => {
            user.activated = false;
            render();
            showCode(main, user.username, code);
          };
        });
        const verb = user.enabled ? 'Отключить' : 'Включить';
        const access = button(verb);
        access.onclick = () => editDialog(main, verb + ' доступ · ' + user.username, verb + ' доступ', [
          el('p', user.enabled ? 'Пользователь потеряет доступ. Его данные сохранятся.' : 'Пользователь сможет снова войти.')
        ], async () => {
          await api(path + (user.enabled ? 'disable' : 'enable'), 'POST', {});
          return () => {
            user.enabled = !user.enabled;
            render();
            note.textContent = 'Доступ изменён · ' + user.username;
          };
        });
        row.append(actions(reset, access));
      }
      rows.append(row);
    });
  }
  render();
}
