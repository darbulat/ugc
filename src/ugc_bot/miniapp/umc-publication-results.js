/* A single work result list shared by a customer and the creators. */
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
  var params = new URLSearchParams(location.search);
  var context = null;
  var backScreen = 'screen-role-choice';
  var deepLinkOpened = false;
  var states = {
    waiting: 'Итог пока не отмечен',
    working: 'Ещё работаем',
    worked: 'Работа состоялась',
    not_agreed: 'Работа не состоялась',
    problem: 'Нужен разбор'
  };
  var reasons = [
    'Не вышли на связь', 'Не сошлись по условиям', 'Сорвались сроки',
    'Не устроило качество работы', 'Подозрение на накрутку'
  ];

  function node(tag, value) {
    var element = document.createElement(tag);
    if (value) element.textContent = value;
    return element;
  }

  function button(label, event) {
    var element = node('button', label);
    element.type = 'button';
    element.className = 'btn btn-secondary';
    element.addEventListener('click', event);
    return element;
  }

  function link(value) {
    try {
      var url = new URL(value);
      if (url.protocol !== 'https:' || url.username || url.password) return null;
      var element = node('a', 'Открыть материал');
      element.href = url.href;
      element.target = '_blank';
      element.rel = 'noopener noreferrer';
      return element;
    } catch (_) {
      return null;
    }
  }

  function uuid(value) {
    var compact = (value || '').replaceAll('-', '').toLowerCase();
    if (!/^[0-9a-f]{32}$/.test(compact)) return null;
    return compact.replace(/^(........)(....)(....)(....)(............)$/, '$1-$2-$3-$4-$5');
  }

  function reasonForm(answer, row, submit) {
    var panel = node('div');
    var select = node('select');
    select.setAttribute('aria-label', 'Причина');
    select.append(new Option('Причина по желанию', ''));
    reasons.forEach(function (reason) { select.append(new Option(reason, reason)); });
    select.append(new Option('Другое', 'other'));
    var comment = node('textarea');
    comment.placeholder = 'Можно добавить комментарий';
    comment.setAttribute('aria-label', 'Комментарий');
    comment.maxLength = 400;
    panel.append(select, comment, button('Сохранить', function () {
      var reason = [select.value === 'other' ? '' : select.value, comment.value.trim()]
        .filter(Boolean).join(' · ');
      submit({answer: answer, reason: reason});
    }));
    if (row.reason) comment.value = row.reason;
    return panel;
  }

  function linkForm(submit) {
    var form = node('form');
    var input = node('input');
    input.type = 'url';
    input.required = true;
    input.maxLength = 2048;
    input.placeholder = 'https://…';
    input.setAttribute('aria-label', 'Ссылка на готовую работу');
    var save = node('button', 'Сохранить ссылку');
    save.type = 'submit';
    save.className = 'btn btn-secondary';
    form.append(input, save);
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      submit({answer: 'worked', url: input.value.trim()});
    });
    return form;
  }

  function card(row, action) {
    var section = node('section');
    section.className = 'umc-order-card';
    section.append(node('h2', row.role === 'client' ? row.creator_name || 'Блогер' : row.title));
    section.append(node('p', states[row.state]));
    if (row.url) {
      var material = link(row.url);
      if (material) section.append(material);
    }

    var panel = node('div');
    async function submit(payload) {
      var current = context;
      if (!current || !current.isCurrent() || section.getAttribute('aria-busy') === 'true') return;
      section.setAttribute('aria-busy', 'true');
      section.querySelectorAll('button').forEach(function (control) { control.disabled = true; });
      status.textContent = '';
      try {
        var path = '/work-results/' + row.order_id + '/' + row.creator_id + '/answer';
        var updated = await current.request(path, payload);
        if (context === current && current.isCurrent()) section.replaceWith(card(updated));
      } catch (_) {
        if (context === current && current.isCurrent()) status.textContent = 'Не удалось сохранить результат. Проверьте данные и попробуйте ещё раз.';
      } finally {
        section.removeAttribute('aria-busy');
        section.querySelectorAll('button').forEach(function (control) { control.disabled = false; });
      }
    }

    function choose(action) {
      if (action === 'link') {
        panel.replaceChildren(linkForm(submit));
      } else if (action === 'worked') {
        var allowWithoutLink = row.role === 'client' ? 'Принять работу' : 'Материал уже у заказчика';
        panel.replaceChildren(button(allowWithoutLink, function () { submit({answer: 'worked'}); }));
        if (!row.url) panel.prepend(linkForm(submit));
      } else if (action === 'not_agreed' || action === 'problem') {
        panel.replaceChildren(reasonForm(action, row, submit));
      } else if (action === 'working') {
        panel.replaceChildren(button('Отметить «Ещё работаем»', function () {
          submit({answer: 'working'});
        }));
      }
    }
    if (!row.url) section.append(button(row.role === 'client' ? 'Добавить ссылку' : 'Сдать ссылку', function () { choose('link'); }));
    if (row.answer !== 'worked') {
      section.append(button(row.role === 'client' ? 'Принять работу' : 'Работа состоялась', function () {
        choose('worked');
      }));
    }
    if (!row.answer || row.answer === 'working') {
      section.append(button('Ещё работаем', function () { submit({answer: 'working'}); }));
      section.append(button('Не состоялась', function () { choose('not_agreed'); }));
    }
    section.append(button('Есть проблема', function () { choose('problem'); }));
    if (row.answer === 'worked') {
      var ratings = node('div');
      ratings.append(node('p', row.rating ? 'Ваша оценка — ' + row.rating : 'Как прошла работа? Оценка по желанию.'));
      for (var score = 1; score <= 5; score += 1) {
        (function (rating) {
          ratings.append(button(String(rating), function () { submit({rating: rating}); }));
        }(score));
      }
      section.append(ratings);
    }
    section.append(panel);
    if (action) choose(action);
    return section;
  }

  async function open(order, creator, action, role) {
    var currentScreen = document.querySelector('.screen.active');
    if (currentScreen && currentScreen !== screen) backScreen = currentScreen.id;
    var request = bridge.createRequestContext();
    context = request;
    title.textContent = 'Результаты работ';
    status.textContent = 'Загружаем результаты…';
    list.replaceChildren();
    bridge.showScreen(screen.id);
    try {
      var rows = await request.request('/work-results/list', {order_id: uuid(order)});
      if (context !== request || !request.isCurrent()) return;
      rows = rows.filter(function (row) {
        return (!role || row.role === role) && (!creator || row.creator_id === uuid(creator));
      });
      if (order && rows.length) title.textContent = rows[0].title;
      rows.forEach(function (row) { list.append(card(row, action)); });
      status.textContent = rows.length ? '' : 'Здесь появятся результаты после передачи контактов.';
    } catch (_) {
      if (context === request && request.isCurrent()) status.textContent = 'Не удалось открыть результаты. Попробуйте открыть их из заказа.';
    }
  }

  window.UMCWorkResults = {open: open};
  creatorEntry.textContent = 'Результаты работ';
  customerEntry.textContent = 'Результаты работ';
  creatorEntry.addEventListener('click', function () { open(null, null, null, 'creator'); });
  customerEntry.addEventListener('click', function () { open(null, null, null, 'client'); });
  back.addEventListener('click', function () {
    context = null;
    list.replaceChildren();
    bridge.showScreen(backScreen);
  });
  document.addEventListener('umc:screen-change', function () {
    var me = window._me || {};
    creatorEntry.hidden = !me.work_results_enabled;
    customerEntry.hidden = !me.work_results_enabled;
    var order = uuid(params.get('work_order'));
    if (me.work_results_enabled && order && !deepLinkOpened) {
      deepLinkOpened = true;
      open(order, params.get('work_creator'), params.get('work_action'));
    }
  });
}());
