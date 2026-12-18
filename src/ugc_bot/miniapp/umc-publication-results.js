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
    archive: 'Архив · только просмотр',
    contract: 'Итог в карточке сотрудничества',
    waiting: 'Итог пока не отмечен',
    confirming: 'Ждём ответ второй стороны. После отправки запроса у неё будет 72 часа.',
    silent: 'Закрыто без подтверждения и без бонусов.',
    undelivered: 'Не удалось подтвердить доставку запроса. Передано на проверку.',
    working: 'Ещё работаем. Повторно запросим итоги через 7 дней.',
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
    var compact = (value || '').replace(/-/g, '').toLowerCase();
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
    form.noValidate = true;
    var input = node('input');
    input.type = 'url';
    input.required = true;
    input.maxLength = 2048;
    input.placeholder = 'https://…';
    input.setAttribute('aria-label', 'Ссылка на готовую работу');
    var save = node('button', 'Сохранить ссылку');
    save.type = 'submit';
    save.className = 'btn btn-secondary';
    var hint = node('p', 'Вставьте ссылку на готовую работу. Проверьте, что она открывается без запроса доступа.');
    hint.className = 'hint';
    var error = node('p');
    error.className = 'error';
    error.setAttribute('role', 'alert');
    form.append(hint, input, error, save);
    input.addEventListener('input', function () {
      input.removeAttribute('aria-invalid');
      error.textContent = '';
    });
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var value = input.value.trim();
      var material = link(value);
      if (!/^https:\/\//i.test(value) || /[\s\\\x00-\x1f\x7f]/.test(value) ||
          !material || material.hostname.indexOf('.') < 0 || value.length > input.maxLength) {
        error.textContent = 'Укажите полную ссылку, которая начинается с https:// и не содержит пробелов.';
        input.setAttribute('aria-invalid', 'true');
        input.focus();
        return;
      }
      submit({answer: 'worked', url: value});
    });
    return form;
  }

  function orderDetails(section, row) {
    var details = node('div');
    var toggle = button('Заказ и контакты', async function () {
      if (toggle.getAttribute('aria-expanded') === 'true') {
        details.replaceChildren();
        toggle.setAttribute('aria-expanded', 'false');
        toggle.textContent = 'Заказ и контакты';
        return;
      }
      var current = context;
      if (!current || !current.isCurrent() || toggle.disabled) return;
      toggle.disabled = true;
      details.textContent = 'Загружаем заказ…';
      try {
        var order = await current.request('/orders/creator/get', {order_id: row.order_id});
        if (context !== current || !current.isCurrent() || !section.isConnected) return;
        window.UMCShell.renderCreatorOrder(details, order);
        toggle.setAttribute('aria-expanded', 'true');
        toggle.textContent = 'Скрыть заказ';
        toggle.scrollIntoView({block: 'start'});
      } catch (error) {
        if (context !== current || !current.isCurrent()) return;
        details.textContent = error.status === 401 ? 'Откройте мини-приложение заново.'
          : error.status === 404 ? 'Контакт по заказу пока недоступен. Обратитесь в поддержку UMC.'
          : 'Не удалось загрузить заказ. Нажмите «Заказ и контакты» ещё раз.';
      } finally {
        toggle.disabled = false;
      }
    });
    toggle.className = 'btn';
    toggle.setAttribute('aria-expanded', 'false');
    details.setAttribute('aria-live', 'polite');
    section.append(toggle, details);
  }

  function saveError(error) {
    if (error.status === 401) return 'Сеанс истёк. Откройте мини-приложение заново.';
    if (error.status === 403 || error.status === 404) return 'Работа недоступна. Проверьте заказ или обратитесь в поддержку UMC.';
    if (error.status === 409) return 'Результат не сохранён. Откройте заказ заново и проверьте, не добавлена ли уже ссылка.';
    if (error.status === 422) return 'Проверьте ссылку и длину комментария.';
    return 'Не удалось подтвердить сохранение. Проверьте соединение и откройте результаты заново.';
  }

  function card(row, action) {
    var section = node('section');
    section.className = 'umc-order-card';
    var heading = row.title;
    if (row.role === 'client') {
      heading = row.creator_name || 'Блогер';
      var handle = row.creator_telegram;
      if (handle && !heading.toLowerCase().split(/\s+/).includes(handle.toLowerCase())) {
        heading += ' ' + handle;
      }
    }
    section.append(node('h2', heading));
    if (row.role === 'client' && row.contact_at) {
      section.append(node('small', 'Контакт передан ' + new Date(row.contact_at).toLocaleString('ru-RU')));
    }
    section.append(node('p', states[row.state]));
    if (row.state === 'confirming') {
      var answers = {worked: 'Работа состоялась', not_agreed: 'Работа не состоялась'};
      if (row.other_answer) section.append(node('p', 'Ответ второй стороны — ' + answers[row.other_answer]));
      if (row.answer) section.append(node('p', 'Ваш ответ — ' + answers[row.answer]));
    }
    if (row.url) {
      var material = link(row.url);
      if (material) section.append(material);
    }

    if (row.role === 'creator') orderDetails(section, row);
    var panel = node('div');
    var feedback = node('p');
    var materialForm = null;
    feedback.className = 'error';
    feedback.setAttribute('role', 'alert');
    async function submit(payload, reportContact) {
      var current = context;
      if (!current || !current.isCurrent() || section.getAttribute('aria-busy') === 'true') return;
      section.setAttribute('aria-busy', 'true');
      var controls = section.querySelectorAll('button:enabled');
      controls.forEach(function (control) { control.disabled = true; });
      feedback.textContent = '';
      try {
        var path = '/work-results/' + row.order_id + '/' + row.creator_id + (reportContact ? '/contact' : '/answer');
        var updated = await current.request(path, payload);
        if (reportContact) {
          if (context === current && current.isCurrent()) panel.replaceChildren(node('p', updated.message));
          return;
        }
        if (context === current && current.isCurrent()) section.replaceWith(card(updated));
      } catch (error) {
        if (context === current && current.isCurrent() && section.isConnected) {
          feedback.textContent = saveError(error);
          feedback.scrollIntoView({block: 'nearest'});
        }
      } finally {
        section.removeAttribute('aria-busy');
        controls.forEach(function (control) { control.disabled = false; });
      }
    }

    function choose(action, trigger) {
      feedback.textContent = '';
      if (trigger) trigger.after(panel, feedback);
      if ((action === 'link' || action === 'worked') && !row.url && !materialForm) {
        materialForm = linkForm(submit);
      }
      if (action === 'link') {
        if (!materialForm) return;
        panel.replaceChildren(materialForm);
      } else if (action === 'worked') {
        var allowWithoutLink = row.role === 'client' ? 'Принять работу' : 'Материал уже у заказчика';
        panel.replaceChildren(button(allowWithoutLink, function () { submit({answer: 'worked'}); }));
        if (!row.url) panel.prepend(materialForm);
      } else if (action === 'contact' && row.role === 'client') {
        panel.replaceChildren(node('p', 'Бот попросит блогера ответить и уточнит у вас результат.'),
          button('Сообщить о проблеме', function () { submit({}, true); }));
      } else if (action === 'not_agreed' || action === 'problem') {
        panel.replaceChildren(reasonForm(action, row, submit));
      } else if (action === 'working') {
        panel.replaceChildren(button('Отметить «Ещё работаем»', function () {
          submit({answer: 'working'});
        }));
      }
      if (trigger) panel.scrollIntoView({block: 'nearest'});
    }
    function option(label, value) {
      var trigger = button(label, function () { choose(value, trigger); });
      section.append(trigger);
      if (value === action) trigger.after(panel, feedback);
    }
    var closed = ['archive', 'contract', 'worked', 'silent', 'not_agreed', 'problem', 'undelivered'].includes(row.state);
    if (!row.url && (!closed || (row.state === 'worked' && row.answer === 'worked'))) {
      option(row.role === 'client' ? 'Добавить ссылку' : 'Сдать ссылку', 'link');
    }
    if (!closed) {
      if (row.answer !== 'worked') {
        option(row.role === 'client' ? 'Принять работу' : 'Работа состоялась', 'worked');
      }
      if (!row.answer || row.answer === 'working') {
        section.append(button('Ещё работаем', function () { submit({answer: 'working'}); }));
        option('Не состоялась', 'not_agreed');
      }
      if (row.role === 'client') option('Не отвечает', 'contact');
      option('Есть проблема', 'problem');
    }
    if (row.state === 'archive') {
      if (row.answer) section.append(node('p', 'Ваш ответ — ' + states[row.answer]));
      if (row.other_answer) section.append(node('p', 'Ответ второй стороны — ' + states[row.other_answer]));
      if (row.rating) section.append(node('p', 'Ваша оценка — ' + row.rating));
    } else if (row.answer === 'worked') {
      var ratings = node('div');
      ratings.append(node('p', row.rating ? 'Ваша оценка — ' + row.rating : 'Как прошла работа? Оценка по желанию.'));
      for (var score = 1; score <= 5; score += 1) {
        (function (rating) {
          ratings.append(button(String(rating), function () { submit({rating: rating}); }));
        }(score));
      }
      section.append(ratings);
    }
    if (!panel.parentNode) section.append(panel, feedback);
    if (!closed && action) choose(action);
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
      if (context === request && request.isCurrent()) {
        status.textContent = 'Не удалось открыть результаты. Проверьте соединение или откройте мини-приложение заново.';
        list.append(button('Повторить загрузку', function () { open(order, creator, action, role); }));
      }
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
    var start = window.__miniapp_platform === 'max' && window.WebApp
      ? new URLSearchParams(window.WebApp.initData || '').get('start_param') : null;
    var order = uuid(/^work-[a-f0-9]{32}$/.test(start) ? start.slice(5) : params.get('work_order'));
    if (me.work_results_enabled && order && !deepLinkOpened) {
      deepLinkOpened = true;
      open(order, params.get('work_creator'), params.get('work_action'));
    }
  });
}());
