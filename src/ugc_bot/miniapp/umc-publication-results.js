/* One list for the author and the customer's review, including Telegram deep links. */
(function () {
  'use strict';
  var bridge = window.__umcAppBridge;
  var screen = document.getElementById('screen-publication-results');
  if (!bridge || !screen) return;

  var list = document.getElementById('publication-results-list');
  var status = document.getElementById('publication-results-status');
  var title = document.getElementById('publication-results-title');
  var creatorEntry = document.getElementById('btn-publication-work');
  var customerEntry = document.getElementById('btn-publication-review');
  var back = document.getElementById('btn-publication-results-back');
  var managerEntry = document.getElementById('btn-manager-publications');
  var params = new URLSearchParams(location.search);
  var deepLink = params.get('publication_result');
  var deepAction = params.get('result_action');
  var context = null;
  var backScreen = 'screen-role-choice';
  var requested = 0;
  var deepLinkOpened = false;
  var labels = {
    waiting: 'Ждём ссылку', review: 'На проверке',
    accepted: 'Работа принята', problem: 'Есть проблема'
  };

  function node(tag, value) {
    var element = document.createElement(tag);
    if (value) element.textContent = value;
    return element;
  }

  function button(label, type) {
    var element = node('button', label);
    element.type = type || 'button';
    element.className = 'btn btn-secondary';
    return element;
  }

  function resultLink(value) {
    try {
      var url = new URL(value);
      if (url.protocol !== 'https:' || url.username || url.password) return null;
      var link = node('a', 'Открыть публикацию');
      link.href = url.href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      return link;
    } catch (_) {
      return null;
    }
  }

  async function send(row, action, payload, control, section) {
    var current = context;
    if (section.getAttribute('aria-busy') === 'true') return;
    section.setAttribute('aria-busy', 'true');
    control.disabled = true;
    try {
      var updated = await current.request('/publication-results/' + row.assignment_id + '/' + action, payload);
      if (current === context && current.isCurrent()) section.replaceWith(card(updated));
    } catch (_) {
      if (current === context && current.isCurrent()) {
        status.textContent = 'Не удалось сохранить. Проверьте данные или обновите список.';
      }
    } finally {
      control.disabled = false;
      section.removeAttribute('aria-busy');
    }
  }

  function formFor(row, section, action) {
    var form = node('form');
    var review = action === 'review';
    var field = node(review ? 'textarea' : 'input');
    var label = node('label', review ? 'Что случилось?' : 'Ссылка на публикацию');
    field.id = 'publication-field-' + row.assignment_id;
    label.htmlFor = field.id;
    field.required = true;
    field.maxLength = review ? 500 : 2048;
    if (!review) field.type = 'url';
    var submit = button(review ? 'Сохранить' : 'Отправить заказчику', 'submit');
    form.append(label, field, submit);
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      status.textContent = '';
      var value = field.value.trim();
      if (!value) {
        field.focus();
        return;
      }
      send(row, action, review ? {decision: 'problem', reason: value} : {url: value}, submit, section);
    });
    return form;
  }

  function card(row, action) {
    var section = node('section');
    section.className = 'umc-order-card';
    var number = row.order_id.replaceAll('-', '').slice(0, 8).toUpperCase();
    section.append(node('h2', row.role === 'manager' ? row.creator : row.title));
    if (row.role === 'customer') section.append(node('p', row.creator));
    var details = node('details');
    details.append(node('summary', 'Детали заказа'), node('p', 'Номер заказа · ' + number));
    var deadline = new Intl.DateTimeFormat('ru-RU', {
      dateStyle: 'medium', timeZone: 'Europe/Moscow'
    }).format(new Date(row.deadline));
    var state = labels[row.status] || '';
    if (row.status === 'waiting' && Date.parse(row.deadline) < Date.now()) state = 'Срок прошёл · ждём ссылку';
    if (row.role === 'creator' && row.status === 'review') state = 'Ссылка на проверке у заказчика';
    section.append(node('p', state), node('p', 'Ссылка до ' + deadline + ' включительно'));
    if (row.url) {
      var link = resultLink(row.url);
      if (link) section.append(link);
    }
    if (row.reason) section.append(node('p', row.reason));
    if (row.role === 'customer' && row.source === 'admin') {
      section.append(node('p', 'Ссылку внёс администратор'));
    }
    if (row.source === 'manager') section.append(node('p', 'Ссылку внёс менеджер'));
    if (!row.active) {
      section.append(details);
      return section;
    }
    if (row.role === 'manager' && row.status === 'waiting') section.append(node('p', 'Добавить ссылку за блогера'));
    if ((row.role === 'creator' || row.role === 'manager') && row.status === 'waiting') section.append(formFor(row, section, 'submit'));
    if (row.role === 'customer' && row.status === 'review') {
      var accept = button('Принять работу');
      var problem = button('Есть проблема');
      var form = formFor(row, section, 'review');
      form.hidden = action !== 'problem';
      accept.addEventListener('click', function () {
        status.textContent = '';
        send(row, 'review', {decision: 'accepted'}, accept, section);
      });
      problem.addEventListener('click', function () {
        form.hidden = false;
        form.querySelector('textarea').focus();
      });
      section.append(accept, problem, form);
    }
    section.append(details);
    return section;
  }

  async function open(role, assignment, action, orderId) {
    var currentScreen = document.querySelector('.screen.active');
    if (currentScreen && currentScreen !== screen) backScreen = currentScreen.id;
    var request = ++requested;
    context = bridge.createRequestContext();
    var current = context;
    title.textContent = role === 'creator' ? 'Мои работы' : role === 'customer' ? 'На проверке' : role === 'manager' ? 'Публикации по заказу' : 'Результат работы';
    status.textContent = 'Загружаем результаты…';
    list.replaceChildren();
    bridge.showScreen(screen.id);
    try {
      var rows = await current.request('/publication-results/list', role === 'manager' ? {manager_order_id: orderId} : assignment ? {assignment_id: assignment} : {});
      if (request !== requested || !current.isCurrent()) return;
      rows = rows.filter(function (row) { return (!role || row.role === role) && (!orderId || row.order_id.replaceAll('-', '') === orderId.replaceAll('-', '')); });
      if (role === 'customer') {
        rows.sort(function (a, b) { return Number(b.status === 'review') - Number(a.status === 'review'); });
      }
      if (role === 'manager' && rows.length) title.textContent = rows[0].title;
      rows.forEach(function (row) { list.append(card(row, action)); });
      status.textContent = rows.length ? '' : 'Здесь появятся работы по заказам.';
    } catch (_) {
      if (request === requested && current.isCurrent()) status.textContent = 'Результат недоступен. Откройте список из личного кабинета.';
    }
  }

  var managerRequest = 0;
  document.addEventListener('umc:manager-order-opened', async function (event) {
    var orderId = event.detail.orderId;
    var request = ++managerRequest;
    managerEntry.hidden = true;
    if (!(window._me || {}).publication_results_enabled) return;
    var current = bridge.createRequestContext();
    try {
      var rows = await current.request('/publication-results/list', {manager_order_id: orderId});
      if (request === managerRequest && current.isCurrent() && window._mgrCurrentOrderId === orderId) {
        managerEntry.hidden = !rows.length;
      }
    } catch (_) { /* Existing manager order actions remain available. */ }
  });
  managerEntry.addEventListener('click', function () { open('manager', null, null, window._mgrCurrentOrderId); });
  creatorEntry.addEventListener('click', function () { open('creator'); });
  customerEntry.addEventListener('click', function () { open('customer'); });
  back.addEventListener('click', function () {
    requested += 1;
    context = null;
    list.replaceChildren();
    bridge.showScreen(backScreen);
  });
  document.addEventListener('umc:screen-change', function () {
    var me = window._me || {};
    creatorEntry.hidden = !me.publication_results_creator;
    customerEntry.hidden = !me.publication_results_customer;
    if (me.publication_results_enabled && /^[a-f0-9-]{32,36}$/i.test(deepLink || '') && !deepLinkOpened) {
      deepLinkOpened = true;
      open(null, deepLink, deepAction);
    }
  });
}());
