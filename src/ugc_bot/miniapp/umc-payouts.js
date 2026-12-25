/* Owner-only payout screens. Authentication stays inside the signed page bridge. */
(function () {
  'use strict';
  var screen = document.getElementById('screen-payouts'), bridge = window.__umcAppBridge;
  var money = window.UMCPayoutMoney, recovery = window.UMCPayoutState;
  if (!screen || !bridge || !bridge.createRequestContext || !money || !recovery) return;
  var copies = {
    ru: {title:'Выплаты',new:'Вывести',edit:'Реквизиты и условия',history:'Ваши заявки',empty:'Заявок пока нет.',available:'Доступно к выводу',unavailable:'Суммы недоступны. Требуется проверка источника.',known_empty:'В журнале пока нет начислений.',paused:'Новые финансовые операции приостановлены. История доступна.',masks:'Сохранённые реквизиты',noMasks:'Нет подходящих сохранённых реквизитов.',terms:'Условия выплаты',accept:'Я прочитал(а) и принимаю показанный документ',save:'Сохранить реквизиты',amount:'Сумма, RUB',help:'Вы запрашиваете весь остаток. Для физлиц сумма к получению может быть меньше из-за НДФЛ.',balanceChanged:'Остаток изменился. Проверьте сумму и подтвердите заявку заново.',reserve:'Подтвердить заявку',review:'Проверьте заявку',explain:'После подтверждения сумма будет зарезервирована. Срок обработки — до 72 часов с момента подачи заявки.',back:'Назад',refresh:'Обновить',loading:'Загрузка…',unknown:'Результат операции пока неизвестен. Не создавайте повторную заявку.',retry:'Повторить исходную заявку',check:'Проверить результат',pending:'Запрос на выплату',storePending:'Проверяем сохранение реквизитов. Повторно вводить данные пока не нужно.',receipt:'Статус при подаче заявки',current:'Текущий статус',newAgain:'Начать новую заявку',storage:'Хранилище недоступно или содержит нераспознанную операцию. Новая операция заблокирована; сохранённые данные не удалены.',capability:'Сейчас новая заявка недоступна. Обновите условия и статус.',session:'Сессия изменилась. Обновите экран перед продолжением.',forbidden:'Выплаты недоступны для этого аккаунта.',error:'Не удалось получить подтверждённые данные. Обновите статус.',changed:'Условия изменились. Обновите экран и примите новое решение.',insufficient:'Доступной суммы недостаточно.',dispute:'Операция требует проверки из-за спора.',debt:'Требуется проверка задолженности.',key:'Шифрование или безопасное создание ключа недоступно. Новая операция отключена.',processing:'В обработке',paid:'Выплачено',blocked:'Требуется проверка',failed:'Не выполнено',rejected:'Отклонено',source:'Данные статуса недоступны',missing:'Опубликованный читаемый документ недоступен.',bigint:'Точное вычисление суммы недоступно в этом браузере. История доступна.',next:'Следующие',asof:'Данные на',document:'Документ',accepted:'Принятые условия',required:'Заполните опубликованные поля и примите документ.',saved:'Реквизиты сохранены',deadline:'Исходный срок обработки',requested:'Заявка создана'},
    en: {title:'Payouts',new:'New request',edit:'Requisites and terms',history:'Your requests',empty:'No requests yet.',available:'Available in the ledger',unavailable:'Amounts unavailable. The source needs checking.',known_empty:'No earnings in the ledger yet.',paused:'New financial operations are paused. History remains available.',masks:'Saved requisites',noMasks:'No usable saved requisites.',terms:'Payout terms',accept:'I have read and accept the displayed document',save:'Save requisites',amount:'Amount, RUB',help:'Your request covers the full available balance. Income tax may reduce the transfer for individuals.',balanceChanged:'Balance changed. Review the new amount before confirming again.',reserve:'Reserve amount',review:'Review your request',explain:'The amount is reserved from available funds. Processing takes up to 72 hours from the original request time. A reservation is not a completed payout. The server checks the final decision again.',back:'Back',refresh:'Refresh',loading:'Loading…',unknown:'The operation result is still unknown. Do not create a duplicate request.',retry:'Retry the original request',check:'Check result',pending:'Original request retained',storePending:'Checking the saved requisites. Private input has been cleared; it will not be submitted again.',receipt:'Original operation receipt',current:'Current status',newAgain:'Start a new request',storage:'Storage is unavailable or contains an unrecognized operation. New operations are blocked; retained data has not been deleted.',capability:'A new request is currently unavailable. Refresh terms and status.',session:'The session changed. Refresh this screen before continuing.',forbidden:'Payouts are unavailable for this account.',error:'Could not obtain confirmed data. Refresh the status.',changed:'Terms changed. Refresh the screen and make a new decision.',insufficient:'Insufficient available amount.',dispute:'A dispute requires review.',debt:'Debt requires review.',key:'Encryption or secure key generation is unavailable. New operations are disabled.',processing:'Processing',paid:'Paid',blocked:'Review required',failed:'Failed',rejected:'Rejected',source:'Status data unavailable',missing:'No readable published document is available.',bigint:'Exact amount processing is unavailable in this browser. History is available.',next:'Next',asof:'Observed at',document:'Document',accepted:'Accepted terms',required:'Complete the published fields and accept the document.',saved:'Requisites saved',deadline:'Original processing deadline',requested:'Requested at'},
    kk: {title:'Төлемдер',new:'Жаңа өтінім',edit:'Деректемелер мен шарттар',history:'Сіздің өтінімдеріңіз',empty:'Өтінімдер әлі жоқ.',available:'Журналда қолжетімді',unavailable:'Сомалар қолжетімсіз. Дереккөзді тексеру қажет.',known_empty:'Журналда әлі есептеулер жоқ.',paused:'Жаңа қаржылық операциялар тоқтатылған. Тарих қолжетімді.',masks:'Сақталған деректемелер',noMasks:'Жарамды сақталған деректемелер жоқ.',terms:'Төлем шарттары',accept:'Көрсетілген құжатты оқыдым және қабылдаймын',save:'Деректемелерді сақтау',amount:'Сома, RUB',help:'Өтінімге барлық қолжетімді қалдық кіреді. Жеке тұлғалардан ЖТС ұсталуы мүмкін.',balanceChanged:'Қалдық өзгерді. Соманы тексеріп, өтінімді қайта растаңыз.',reserve:'Соманы резервтеу',review:'Өтінімді тексеріңіз',explain:'Сома қолжетімді қалдықтан резервтеледі. Өңдеу бастапқы өтінім уақытынан 72 сағатқа дейін созылады. Резервтеу төлемнің аяқталғанын білдірмейді. Сервер соңғы шешімді қайта тексереді.',back:'Артқа',refresh:'Жаңарту',loading:'Жүктелуде…',unknown:'Операция нәтижесі әлі белгісіз. Қайталанатын өтінім жасамаңыз.',retry:'Бастапқы өтінімді қайталау',check:'Нәтижені тексеру',pending:'Бастапқы өтінім сақталған',storePending:'Деректемелердің сақталуы тексерілуде. Жеке деректер өшірілді; қайта жіберілмейді.',receipt:'Операцияның бастапқы нәтижесі',current:'Ағымдағы мәртебе',newAgain:'Жаңа өтінім бастау',storage:'Сақтау қолжетімсіз немесе белгісіз операция бар. Жаңа операция бұғатталды; сақталған деректер өшірілмеді.',capability:'Қазір жаңа өтінім қолжетімсіз. Шарттар мен мәртебені жаңартыңыз.',session:'Сессия өзгерді. Жалғастырмас бұрын экранды жаңартыңыз.',forbidden:'Бұл аккаунт үшін төлемдер қолжетімсіз.',error:'Расталған деректер алынбады. Мәртебені жаңартыңыз.',changed:'Шарттар өзгерді. Экранды жаңартып, жаңа шешім қабылдаңыз.',insufficient:'Қолжетімді сома жеткіліксіз.',dispute:'Дауға байланысты тексеру қажет.',debt:'Берешекті тексеру қажет.',key:'Шифрлау немесе қауіпсіз кілт жасау қолжетімсіз. Жаңа операция өшірілген.',processing:'Өңделуде',paid:'Төленді',blocked:'Тексеру қажет',failed:'Орындалмады',rejected:'Қабылданбады',source:'Мәртебе деректері қолжетімсіз',missing:'Оқылатын жарияланған құжат қолжетімсіз.',bigint:'Бұл браузерде соманы дәл өңдеу қолжетімсіз. Тарих қолжетімді.',next:'Келесі',asof:'Деректер уақыты',document:'Құжат',accepted:'Қабылданған шарттар',required:'Жарияланған өрістерді толтырып, құжатты қабылдаңыз.',saved:'Деректемелер сақталды',deadline:'Бастапқы өңдеу мерзімі',requested:'Өтінім уақыты'},
    be: {title:'Выплаты',new:'Новая заяўка',edit:'Рэквізіты і ўмовы',history:'Вашы заяўкі',empty:'Заявак пакуль няма.',available:'Даступна паводле журнала',unavailable:'Сумы недаступныя. Патрэбная праверка крыніцы.',known_empty:'У журнале пакуль няма налічэнняў.',paused:'Новыя фінансавыя аперацыі прыпыненыя. Гісторыя даступная.',masks:'Захаваныя рэквізіты',noMasks:'Няма прыдатных захаваных рэквізітаў.',terms:'Умовы выплаты',accept:'Я прачытаў(-ла) і прымаю паказаны дакумент',save:'Захаваць рэквізіты',amount:'Сума, RUB',help:'Заяўка на ўвесь даступны астатак. З фізічных асоб можа ўтрымлівацца падаходны падатак.',balanceChanged:'Астатак змяніўся. Праверце суму і пацвердзіце заяўку нанова.',reserve:'Зарэзерваваць суму',review:'Праверце заяўку',explain:'Сума рэзервуецца з даступнага астатку. Апрацоўка — да 72 гадзін ад зыходнага часу заяўкі. Рэзерваванне яшчэ не азначае выплату. Сервер правярае канчатковае рашэнне.',back:'Назад',refresh:'Абнавіць',loading:'Загрузка…',unknown:'Вынік аперацыі пакуль невядомы. Не стварайце паўторную заяўку.',retry:'Паўтарыць зыходную заяўку',check:'Праверыць вынік',pending:'Зыходная заяўка захаваная',storePending:'Правяраем захаванне рэквізітаў. Прыватныя даныя выдаленыя; паўторна яны не адпраўляюцца.',receipt:'Зыходны вынік аперацыі',current:'Бягучы статус',newAgain:'Пачаць новую заяўку',storage:'Сховішча недаступнае або змяшчае невядомую аперацыю. Новыя аперацыі заблакаваныя; даныя не выдаленыя.',capability:'Новая заяўка зараз недаступная. Абнавіце ўмовы і статус.',session:'Сесія змянілася. Абнавіце экран перад працягам.',forbidden:'Выплаты недаступныя для гэтага акаўнта.',error:'Не атрымалася атрымаць пацверджаныя даныя. Абнавіце статус.',changed:'Умовы змяніліся. Абнавіце экран і прыміце новае рашэнне.',insufficient:'Даступнай сумы недастаткова.',dispute:'Патрэбная праверка праз спрэчку.',debt:'Патрэбная праверка запазычанасці.',key:'Шыфраванне або бяспечнае стварэнне ключа недаступнае. Новая аперацыя адключаная.',processing:'У апрацоўцы',paid:'Выплачана',blocked:'Патрэбная праверка',failed:'Не выканана',rejected:'Адхілена',source:'Даныя статусу недаступныя',missing:'Апублікаваны чытэльны дакумент недаступны.',bigint:'Дакладная апрацоўка сумы недаступная ў гэтым браўзеры. Гісторыя даступная.',next:'Наступныя',asof:'Даныя на',document:'Дакумент',accepted:'Прынятыя ўмовы',required:'Запоўніце апублікаваныя палі і прыміце дакумент.',saved:'Рэквізіты захаваныя',deadline:'Зыходны тэрмін апрацоўкі',requested:'Заяўка створаная'},
    uz: {title:'To‘lovlar',new:'Yangi ariza',edit:'Rekvizitlar va shartlar',history:'Arizalaringiz',empty:'Hali arizalar yo‘q.',available:'Jurnalda mavjud',unavailable:'Summalar mavjud emas. Manbani tekshirish kerak.',known_empty:'Jurnalda hali hisoblashlar yo‘q.',paused:'Yangi moliyaviy operatsiyalar to‘xtatilgan. Tarix mavjud.',masks:'Saqlangan rekvizitlar',noMasks:'Yaroqli saqlangan rekvizitlar yo‘q.',terms:'To‘lov shartlari',accept:'Ko‘rsatilgan hujjatni o‘qidim va qabul qilaman',save:'Rekvizitlarni saqlash',amount:'Summa, RUB',help:'Arizaga barcha mavjud qoldiq kiradi. Jismoniy shaxslardan daromad solig‘i ushlanishi mumkin.',balanceChanged:'Qoldiq o‘zgardi. Summani tekshiring va arizani qayta tasdiqlang.',reserve:'Summani zaxiralash',review:'Arizani tekshiring',explain:'Summa mavjud qoldiqdan zaxiralanadi. Ko‘rib chiqish dastlabki ariza vaqtidan 72 soatgacha davom etadi. Zaxiralash to‘lov tugaganini bildirmaydi. Server yakuniy qarorni yana tekshiradi.',back:'Orqaga',refresh:'Yangilash',loading:'Yuklanmoqda…',unknown:'Operatsiya natijasi hali noma’lum. Takroriy ariza yaratmang.',retry:'Dastlabki arizani takrorlash',check:'Natijani tekshirish',pending:'Dastlabki ariza saqlangan',storePending:'Rekvizitlar saqlanishi tekshirilmoqda. Shaxsiy ma’lumotlar o‘chirildi; qayta yuborilmaydi.',receipt:'Operatsiyaning dastlabki natijasi',current:'Joriy holat',newAgain:'Yangi ariza boshlash',storage:'Saqlash mavjud emas yoki noma’lum operatsiya bor. Yangi operatsiyalar bloklandi; ma’lumotlar o‘chirilmadi.',capability:'Hozir yangi ariza mavjud emas. Shartlar va holatni yangilang.',session:'Sessiya o‘zgardi. Davom etishdan oldin ekranni yangilang.',forbidden:'Bu hisob uchun to‘lovlar mavjud emas.',error:'Tasdiqlangan ma’lumotlar olinmadi. Holatni yangilang.',changed:'Shartlar o‘zgardi. Ekranni yangilab, yangi qaror qabul qiling.',insufficient:'Mavjud summa yetarli emas.',dispute:'Nizo sababli tekshirish kerak.',debt:'Qarzdorlikni tekshirish kerak.',key:'Shifrlash yoki xavfsiz kalit yaratish mavjud emas. Yangi operatsiya o‘chirilgan.',processing:'Ko‘rib chiqilmoqda',paid:'To‘langan',blocked:'Tekshirish kerak',failed:'Bajarilmadi',rejected:'Rad etilgan',source:'Holat ma’lumotlari mavjud emas',missing:'O‘qiladigan nashr etilgan hujjat mavjud emas.',bigint:'Bu brauzerda summani aniq qayta ishlash mavjud emas. Tarix mavjud.',next:'Keyingi',asof:'Kuzatilgan vaqt',document:'Hujjat',accepted:'Qabul qilingan shartlar',required:'Nashr etilgan maydonlarni to‘ldiring va hujjatni qabul qiling.',saved:'Rekvizitlar saqlandi',deadline:'Dastlabki ko‘rib chiqish muddati',requested:'Ariza vaqti'}
  };
  var state = {generation:0, reviewGeneration:0, detailGeneration:0, detailSelected:null, bound:null, partition:null, context:null, step:'home', busy:false, returnScreen:'screen-partner', masks:[], allMasksLoaded:false, rows:[], owned:new Set(), selected:null, pending:null, receipt:null, current:null, secret:null, storageBlocked:false};
  function c() { return copies[(window._me || {}).locale] || copies.ru; }
  function el(tag,text,className,id) { var n=document.createElement(tag); if (text != null) n.textContent=String(text); if (className) n.className=className; if (id) n.id=id; return n; }
  function byId(id) { return document.getElementById(id); }
  function sync() { if (window.UMCShell) window.UMCShell.syncControls(); }
  function active() { return screen.classList.contains('active'); }
  function setStep(step) {
    state.step=step;
    state.detailGeneration++;
    state.detailSelected=null;
    state.current=null;
  }
  function renderBackgroundPage(kind) {
    // Unrelated read data may arrive while private input or a reviewed tuple
    // is active. Keep it in memory; the next explicit stage render uses it.
    if (!state.pending && (state.step==='home' || (kind==='masked' && state.step==='choose'))) render();
  }
  function clearSecrets() { screen.querySelectorAll('[data-payout-secret]').forEach(function(n) { n.value=''; }); if (state.secret) Object.keys(state.secret).forEach(function(k) { delete state.secret[k]; }); state.secret=null; var form=byId('payout-secret-form'); if (form) form.remove(); }
  function invalidate() { clearSecrets(); state.generation++; state.reviewGeneration++; state.review=null; if (state.bound) state.bound.dispose(); state.bound=null; state.context=null; state.partition=null; state.previewToken=null; state.pending=null; state.receipt=null; state.current=null; state.selected=null; state.masks=[]; state.rows=[]; state.owned=new Set(); state.lastError=null; state.refreshAfter=false; state.busy=false; setStep('home'); if (active()) { render(); error(c().session); } sync(); }
  function valid(generation,bound) { if (!active() || generation !== state.generation || bound !== state.bound) return false; if (!bound || !bound.isCurrent()) { invalidate(); return false; } return true; }
  function guard() { return valid(state.generation,state.bound); }
  function error(message) { var n=byId('payout-error'); if (n) { n.textContent=message; n.focus(); } }
  function safeError(e) { var code=e && e.message; if (e && (e.code==='payout_context_changed' || e.status===401)) return c().session; if (e && e.status===403) return c().forbidden; if (e && e.status===409) return c().changed; var known={payout_full_balance_required:'changed',payout_available_insufficient:'insufficient',payout_debt_manual_review_required:'debt',payout_requirements_changed:'changed',payout_readable_acceptance_required:'changed',financial_payouts_disabled:'paused',payout_encryption_configuration_required:'key',payout_requisites_authentication_failed:'key',published_payout_requirements_required:'missing',payout_readable_terms_required:'missing',work_disputed:'dispute',payout_item_corrected_review_required:'dispute',payout_version_conflict:'changed',payout_document_mismatch:'changed',financial_principal_changed:'session',payout_source_unavailable:'unavailable',payout_source_integrity_required:'unavailable',payout_wallet_missing:'unavailable',payout_state_reconciliation_required:'unavailable',reconciliation_mismatch_audit_required:'unavailable',payout_read_identity_invalid:'session',payout_identity_invalid:'session',existing_payout_account_required:'forbidden',payout_read_forbidden:'forbidden',payout_requisites_unavailable:'changed',payout_accepted_terms_and_fields_required:'required',payout_requisites_fields_invalid:'required',payout_requisites_permitted_value_required:'required',payout_acceptance_required:'required'}; return c()[known[code]] || c().error; }
  function button(label,id,handler,primary) { var b=el('button',label,'btn'+(primary?'':' btn-secondary'),id); b.type='button'; b.disabled=state.busy; if(primary) b.dataset.umcPrimary='30'; b.addEventListener('click',function() { if (!b.disabled && (active() || b.hasAttribute('data-payouts-open'))) handler(); }); return b; }
  function card(title,id) { var n=el('section',null,'umc-payout-card',id); if(title)n.appendChild(el('h2',title)); return n; }
  function line(parent,label,value) { var pair=el('div',null,'umc-payout-pair'); pair.appendChild(el('dt',label)); pair.appendChild(el('dd',value)); parent.appendChild(pair); }
  function date(value) { var d=new Date(value); return value && !isNaN(d.getTime()) ? d.toISOString().replace('T',' ').slice(0,16)+' UTC' : c().source; }
  function status(value) { if (['reserved','approved','executing'].indexOf(value)>=0) return c().processing; return c()[value] || c().source; }
  function showRequest(row,parent) { var dl=el('dl'); var labels=money.labels(),split=money.canonical(row.ndfl_minor)&&money.canonical(row.net_minor);
    line(dl,split?labels[0]:c().amount,money.format(row.amount_minor)||c().unavailable);
    if(split){line(dl,labels[1],money.format(row.ndfl_minor));line(dl,labels[2],money.format(row.net_minor));}
    line(dl,c().current,status(row.state)); line(dl,c().masks,row.masked_label||c().noMasks); line(dl,c().requested,date(row.requested_at)); line(dl,c().deadline,date(row.deadline_at)); line(dl,c().asof,date(row.as_of)); if(row.block_reason)line(dl,c().blocked,safeError({message:row.block_reason})); parent.appendChild(dl); }
  function ownerRow(row) { var safe={}; ['request_id','requisites_id','requirements_id','amount_minor','ndfl_minor','net_minor','currency','requested_at','deadline_at','state','version','masked_label','block_reason','as_of'].forEach(function(k){safe[k]=row[k];}); return safe; }
  function requirementsReady(r) { return r && r.enabled === true && r.readable === true && recovery.validId(r.requirements_id) && r.document && recovery.validId(r.document.document_id) && /^[0-9a-f]{64}$/.test(r.document.sha256) && typeof r.document.content_text==='string' && Array.isArray(r.required_fields) && Array.isArray(r.field_definitions) && r.required_fields.length <= 30 && r.field_definitions.length===r.required_fields.length && r.field_definitions.every(function(f){return r.required_fields.indexOf(f.key)>=0 && typeof f.key==='string' && /^[a-z][a-z0-9_]{0,63}$/.test(f.key);}); }
  function can(action) { return !!state.context && state.context.capabilities[action]===true; }
  function newAllowed() { return !state.pending && !state.storageBlocked && money.available() && recovery.available() && !!state.bound && can('begin_request'); }
  function render() {
    clearSecrets(); screen.replaceChildren(); screen.setAttribute('aria-busy',String(state.busy));
    var heading=el('h1',c().title,null,'payout-title'); heading.tabIndex=-1; screen.appendChild(heading);
    var err=el('p','','error','payout-error'); err.tabIndex=-1; err.setAttribute('role','alert'); screen.appendChild(err);
    var live=el('p',state.busy?c().loading:'','hint','payout-live'); live.setAttribute('role','status'); live.setAttribute('aria-live','polite'); screen.appendChild(live);
    if(state.context&&state.step!=='amount'&&state.step!=='review') {
      var financial=state.context.financial||{}, notice=card(null,'payout-balance');
      if(financial.state==='known_empty') notice.appendChild(el('p',c().known_empty));
      else if(financial.state!=='ready' || !financial.balances || money.format(financial.balances.available_minor)===null) notice.appendChild(el('p',c().unavailable));
      else { notice.appendChild(el('p',c().available,'hint')); notice.appendChild(el('p',money.format(financial.balances.available_minor),'umc-payout-money')); }
      notice.appendChild(el('p',c().asof+': '+date(state.context.as_of),'hint')); if(state.context.writes_paused)notice.appendChild(el('p',c().paused,'hint'));var messages=new Set();(state.context.blockers||[]).forEach(function(code){var message=safeError({message:code});if(!messages.has(message)){notice.appendChild(el('p',message,'hint'));messages.add(message);}});screen.appendChild(notice);
    }
    if(!money.available())screen.appendChild(el('p',c().bigint,'hint'));
    if(!recovery.available())screen.appendChild(el('p',c().key,'hint'));
    if(state.storageBlocked)screen.appendChild(el('p',c().storage,'error'));
    if(state.pending) renderPending();
    else if(state.step==='terms')renderTerms();
    else if(state.step==='choose')renderChoices();
    else if(state.step==='amount'||state.step==='review')renderAmount();
    else renderHome();
    var adminCopy={ru:['Очередь выплат','Требования к выплатам'],en:['Payout queue','Payout requirements'],kk:['Төлемдер кезегі','Төлем талаптары'],be:['Чарга выплат','Патрабаванні да выплат'],uz:['To‘lov navbati','To‘lov talablari']}[(window._me||{}).locale]||['Очередь выплат','Требования к выплатам'];
    ['queue','requirements'].forEach(function(mode,i){if(can('read_admin_'+(mode==='queue'?'queue':'requirements'))&&window.UMCPayoutAdmin)screen.appendChild(button(adminCopy[i],'payout-admin-'+mode,function(){if(guard())window.UMCPayoutAdmin.open(mode);}));});
    screen.appendChild(button(c().refresh,'payout-refresh',function(){ refresh(); }));
    var back=button(c().back,'payout-back',backAction);back.dataset.umcBack='';back.disabled=false;screen.appendChild(back);sync();
  }
  function usableMasks(){
    return state.masks.filter(function(m){return m.usable===true&&recovery.validId(m.requisites_id);});
  }
  function showForm(){
    setStep('terms');
    render();
    focusHeading();
  }
  function beginPreview(mask){
    if(state.busy||!guard()||!newAllowed()||!fullAmount())return;
    state.selected=mask;
    state.review=null;
    setStep('amount');
    previewAmount();
    focusHeading();
  }
  function renderHome() {
    var choices=usableMasks(), amount=fullAmount();
    // A single visible row on a paginated list is not a unique destination.
    var single=state.allMasksLoaded&&choices.length===1?choices[0]:null;
    if(single)screen.appendChild(el('p',single.masked_label||c().noMasks,'hint','payout-destination'));
    var b=button(c().new+(amount?' '+money.format(amount):''),'payout-new',function(){
      if(!guard()||!newAllowed())return;
      if(single)return beginPreview(single);
      if(state.allMasksLoaded&&!choices.length&&can('store_requisites'))return showForm();
      setStep('choose');
      render();
      focusHeading();
    });
    b.classList.remove('btn-secondary');
    b.disabled=state.busy||!newAllowed()||!amount;
    screen.appendChild(b);
    var edit=button(c().edit,'payout-edit',function(){if(guard())showForm();});edit.disabled=state.busy||!can('store_requisites')||state.storageBlocked||!money.available()||!recovery.available();screen.appendChild(edit);
    var history=card(c().history,'payout-history'); if(!can('read_own_requests'))history.appendChild(el('p',c().forbidden));else { if(!state.rows.length)history.appendChild(el('p',c().empty,'hint'));state.rows.forEach(function(row){var item=card(null);showRequest(row,item);item.appendChild(button(c().current,null,function(){detail(row.request_id);}));history.appendChild(item);}); if(state.ownCursor)history.appendChild(button(c().next,'payout-own-next',function(){loadPage('own',state.ownCursor);})); } screen.appendChild(history);
    if(state.current){var current=card(c().current,'payout-current');showRequest(state.current,current);screen.appendChild(current);}
  }
  function renderChoices() {
    var masks=card(c().masks,'payout-masks'),usable=usableMasks();
    if(!usable.length)masks.appendChild(el('p',c().noMasks));
    usable.forEach(function(m){
      var b=button(m.masked_label||c().noMasks,null,function(){beginPreview(m);});
      b.dataset.payoutMask='';
      masks.appendChild(b);
    });
    if(state.maskCursor)masks.appendChild(button(c().next,'payout-mask-next',function(){loadPage('masked',state.maskCursor);}));
    screen.appendChild(masks);
    var edit=button(c().edit,'payout-edit',function(){if(guard())showForm();});
    edit.disabled=state.busy||!can('store_requisites');
    screen.appendChild(edit);
  }
  function publishedText(values,source,fallback) { if(!values || typeof values!=='object')return fallback;var locales=[(window._me||{}).locale,source,'ru'].concat(Object.keys(values));for(var i=0;i<locales.length;i++){var value=values[locales[i]];if(typeof value==='string'&&value.trim())return value;}return fallback; }
  function rubOption(value) {
    var labels={
      'Счёт':{en:'Bank account',kk:'Банк шоты',be:'Рахунак',uz:'Bank hisobi'},
      'СБП':{en:'SBP',uz:'SBP'},
      'Физическое лицо':{en:'Individual',kk:'Жеке тұлға',be:'Фізічная асоба',uz:'Jismoniy shaxs'},
      'Самозанятый':{en:'Self-employed',kk:'Өзін-өзі жұмыспен қамтыған',be:'Самазаняты',uz:'O‘zini o‘zi band qilgan'},
      'ИП':{en:'Individual entrepreneur',kk:'Жеке кәсіпкер',be:'ІП',uz:'Yakka tartibdagi tadbirkor'}
    };
    var locale=(window._me||{}).locale;
    return (labels[value]||{})[locale]||value;
  }
  function renderTerms() {
    var r=state.context&&state.context.requirements;if(!requirementsReady(r)){screen.appendChild(el('p',c().missing,'hint'));return;}
    var legal=card(c().terms),ref=el('details');
    ref.append(el('summary',c().document+' · '+r.document.source_locale+' / '+r.version),
      el('p',r.document.sha256,'umc-payout-reference'));
    legal.append(el('div',r.document.content_text,'umc-payout-document','payout-document'),ref);
    screen.appendChild(legal);
    var form=el('form',null,null,'payout-secret-form');form.autocomplete='off';state.secret={};
    var routed=r.required_fields.indexOf('rub_method')!==-1;
    var fields=new Map();
    r.field_definitions.forEach(function(field,index){
      var inputId='payout-field-'+index;
      var label=el('label',publishedText(field.labels,r.document.source_locale,field.key));
      label.htmlFor=inputId;
      var help=el('p',publishedText(field.help,r.document.source_locale,''),'hint',inputId+'-help');
      var input=el(Array.isArray(field.allowed_values)?'select':'input');
      input.id=inputId;
      input.name=field.key;
      input.dataset.payoutSecret='';
      input.required=true;
      input.setAttribute('aria-describedby',inputId+'-help payout-error');
      if(input.tagName==='SELECT'){
        var sbp=routed&&field.key==='rub_method'&&field.allowed_values.includes('СБП');
        if(!sbp)input.appendChild(el('option',''));
        var options=sbp?['СБП'].concat(field.allowed_values.filter(function(v){return v!=='СБП';})):field.allowed_values;
        options.forEach(function(value){
          var option=el('option',routed?rubOption(value):value);
          option.value=value;
          input.appendChild(option);
        });
      }else{
        input.type='text';
        input.maxLength=2000;
        input.autocomplete='off';
        if(routed){
          if(field.key==='ru_bank_bik'||field.key==='bank_account'){
            input.inputMode='numeric';
            input.pattern=field.key==='ru_bank_bik'?'[0-9]{9}':'[0-9]{20}';
          }
          if(field.key==='sbp_phone'){
            input.inputMode='tel';
            input.pattern='\\+7[0-9]{10}';
          }
          if(field.key==='recipient_name')input.pattern='(?=.*\\p{L})[^\\p{N}\\p{C}]+';
          if(field.key==='sbp_bank')input.pattern='.*\\p{L}.*';
        }
      }
      fields.set(field.key,{label:label,help:help,input:input});
      form.append(label,help,input);
    });
    if(routed){
      var method=fields.get('rub_method').input;
      function chooseMethod(event){
        fields.forEach(function(row,key){
          var route=key==='sbp_phone'||key==='sbp_bank'?'СБП':
            key==='ru_bank_bik'||key==='bank_account'?'Счёт':null;
          if(!route)return;
          var hide=method.value!==route;
          row.label.hidden=row.help.hidden=row.input.hidden=hide;
          row.input.disabled=hide;
          if(hide)row.input.value='';
        });
        if(event)byId('payout-accept').checked=false;
      }
      method.addEventListener('change',chooseMethod);
      chooseMethod();
    }
    var label=el('label',null,'umc-payout-accept'),checkbox=el('input',null,null,'payout-accept');checkbox.type='checkbox';checkbox.required=true;label.appendChild(checkbox);label.appendChild(el('span',c().accept));form.appendChild(label);var save=button(c().save,'payout-save',function(){saveRequisites(r);},true);save.disabled=state.busy||!can('store_requisites')||state.storageBlocked||!money.available()||!recovery.available();form.appendChild(save);form.addEventListener('submit',function(e){e.preventDefault();saveRequisites(r);});screen.appendChild(form);
  }
  function fullAmount() {
    var financial=state.context&&state.context.financial;
    var value=financial&&financial.balances&&financial.balances.available_minor;
    return financial&&financial.state==='ready'&&financial.currency==='RUB'&&money.canonical(value)&&value!=='0'?value:null;
  }
  function renderAmount() {
    if(!state.selected){setStep('choose');renderChoices();return;}
    var amount=fullAmount(), box=card(state.review?c().review:money.labels()[0],state.review?'payout-review':null);
    box.appendChild(el('p',money.format(amount)||c().unavailable,'umc-payout-money','payout-amount'));
    box.appendChild(el('p',state.selected.masked_label||c().noMasks));
    box.appendChild(el('p',c().help,'hint'));
    if(state.review){
      var ref=el('details');
      ref.append(el('summary',c().accepted),el('p',state.selected.document_id+' / '+state.selected.document_hash,'umc-payout-reference'));
      box.append(ref,el('p',c().explain,'hint'));
      var reserve=button(c().reserve,'payout-reserve',reserveNew,true);
      reserve.disabled=state.busy||!newAllowed();
      box.appendChild(reserve);
    }
    screen.appendChild(box);
  }
  function renderPending() {
    var pending=state.pending,request=pending.action==='RequestPayout';
    var box=card(request?c().pending:state.receipt?c().saved:c().edit,'payout-pending');
    box.setAttribute('role','status');
    box.setAttribute('aria-live','polite');
    if(!state.receipt){
      box.appendChild(el('p',request?c().unknown:c().storePending));
      if(request)box.appendChild(el('p',money.format(pending.amount_minor),'umc-payout-money'));
    }else if(request){
      box.appendChild(el('p',c().receipt));
      showRequest(state.receipt,box);
    }else{
      box.appendChild(el('p',state.receipt.masked_label||c().noMasks));
    }
    if(!state.receipt||request)box.appendChild(button(c().check,'payout-check',checkPending));
    if(!state.receipt&&request){var retry=button(c().retry,'payout-retry',function(){sendReserve(state.pending);});retry.disabled=state.busy;box.appendChild(retry);}
    if(state.receipt){
      var saved=!request&&can('begin_request')?state.receipt:null;
      var again=button(saved?c().review:c().newAgain,'payout-new-again',function(){
        if(!guard()||state.busy||state.pending!==pending)return;
        if(!recovery.clear(state.partition,pending)){error(c().storage);return;}
        state.pending=null;
        state.receipt=null;
        state.current=null;
        refresh(saved);
      },!!saved);
      again.disabled=state.busy||(request&&!state.current);
      box.appendChild(again);
    }
    screen.appendChild(box);if(state.current){var current=card(c().current,'payout-current');showRequest(state.current,current);screen.appendChild(current);}
  }
  function focusHeading(){var h=byId('payout-title');if(h)h.focus();}
  function backAction(){if(state.busy){clearSecrets();}if(state.step!=='home'&&!state.pending){clearSecrets();setStep('home');state.review=null;state.reviewGeneration++;state.previewToken=null;state.busy=false;render();focusHeading();return;}var target=state.returnScreen;invalidate();bridge.showScreen(target);}
  function setMasks(data,initial){
    state.allMasksLoaded=initial&&data.has_more===false&&!data.next_cursor;
    state.masks=data.entries.map(function(row){
      var safe={};
      ['requisites_id','requirements_id','document_id','document_hash','requirements_version','masked_label','usable'].forEach(function(k){safe[k]=row[k];});
      return safe;
    });
    state.maskCursor=data.has_more&&typeof data.next_cursor==='string'?data.next_cursor:null;
  }
  function loadPage(kind,cursor){if(!guard())return;var generation=state.generation,bound=state.bound;return bound.request('/payouts/read/'+kind,{limit:20,cursor:cursor||null}).then(function(data){if(!valid(generation,bound))return;if(!data||!Array.isArray(data.entries))throw new Error();if(kind==='own'){state.rows=data.entries.map(ownerRow);state.rows.forEach(function(row){if(recovery.validId(row.request_id))state.owned.add(row.request_id);});state.ownCursor=data.has_more&&typeof data.next_cursor==='string'?data.next_cursor:null;}else setMasks(data,!cursor);renderBackgroundPage(kind);}).catch(function(e){if(valid(generation,bound))error(safeError(e));});}
  function refresh(saved){
    if(state.busy)return;
    clearSecrets();
    state.masks=[];
    state.maskCursor=null;
    state.allMasksLoaded=false;
    state.selected=null;
    state.review=null;
    state.reviewGeneration++;
    setStep('home');
    if(!state.bound||!state.bound.isCurrent()){
      if(state.bound)state.bound.dispose();
      state.bound=bridge.createRequestContext();
    }
    var generation=++state.generation,bound=state.bound;
    state.busy=true;
    render();
    return bound.request('/payouts/read/context',{limit:20,cursor:null}).then(function(data){
      if(!valid(generation,bound))return;
      if(!data||!recovery.validId(data.actor_id))throw new Error();
      var partition=Object.freeze({actor_id:data.actor_id,platform:window.__miniapp_platform||'telegram'});
      if(state.partition&&(state.partition.actor_id!==partition.actor_id||state.partition.platform!==partition.platform)){
        invalidate();
        return;
      }
      state.partition=partition;
      var page=data.masked_requisites,hasMasks=page&&Array.isArray(page.entries);
      if(hasMasks)setMasks(page,true);
      var capabilities={};
      ['begin_request','store_requisites','read_own_requests','read_admin_queue','read_admin_requirements','publish_requirements'].forEach(function(key){
        capabilities[key]=!!data.capabilities&&data.capabilities[key]===true;
      });
      state.context={
        actor_id:data.actor_id,as_of:data.as_of,financial:data.financial,writes_paused:data.writes_paused,
        requirements:data.requirements,capabilities:capabilities,
        blockers:Array.isArray(data.blockers)?data.blockers.filter(function(code){return typeof code==='string';}):[]
      };
      var stored=recovery.read(partition);
      state.storageBlocked=stored.status==='blocked';
      state.pending=stored.record;
      state.receipt=null;
      state.current=null;
      state.busy=false;
      // Only a verified receipt can resume a freshly saved destination.
      var match=saved&&usableMasks().find(function(m){
        return m.requisites_id===saved.requisites_id&&m.requirements_id===saved.requirements_id&&
          m.document_id===saved.document_id&&m.document_hash===saved.document_hash;
      });
      if(match&&newAllowed()&&fullAmount())beginPreview(match);
      else render();
      var reads=[];
      if(can('read_own_requests'))reads.push(loadPage('own',null));
      if(!hasMasks)reads.push(loadPage('masked',null));
      if(state.pending)reads.push(checkPending());
      return Promise.all(reads);
    }).catch(function(e){
      if(valid(generation,bound)){
        state.busy=false;
        state.context=null;
        render();
        error(safeError(e));
      }
    });
  }
  function capture(record){return {generation:state.generation,bound:state.bound,partition:state.partition,record:record};}
  function currentOperation(op){return valid(op.generation,op.bound)&&recovery.equal(recovery.read(op.partition).record,op.record)&&recovery.equal(state.pending,op.record);}
  function receiptMatches(record,action,result){if(!result||action!==record.action||!recovery.validId(result.requisites_id)||!recovery.validId(result.requirements_id))return false;if(action==='StorePayoutRequisites')return result.requirements_id===record.requirements_id&&result.document_id===record.document_id&&result.document_hash===record.document_hash;return recovery.validId(result.request_id)&&result.requisites_id===record.requisites_id&&result.amount_minor===record.amount_minor&&result.currency===record.currency;}
  function acceptReceipt(op,action,result){if(!currentOperation(op)||!receiptMatches(op.record,action,result))return false;if(action==='RequestPayout'){state.receipt=ownerRow(result);state.owned.add(result.request_id);state.current=null;detail(result.request_id,op);}else{state.receipt={requisites_id:result.requisites_id,requirements_id:result.requirements_id,document_id:result.document_id,document_hash:result.document_hash,masked_label:typeof result.masked_label==='string'?result.masked_label:null};}return true;}
  function checkPending(){if(!guard()||!state.pending)return;var op=capture(state.pending);return op.bound.request('/payouts/operations/status',{operation_key:op.record.operation_key}).then(function(data){if(!currentOperation(op))return;if(data.recorded===true)acceptReceipt(op,data.action,data.result);render();}).catch(function(e){if(currentOperation(op))error(safeError(e));});}
  function detail(id,operation) {
    if(!guard()||!recovery.validId(id)||!state.owned.has(id))return;
    var generation=state.generation,bound=state.bound,read=++state.detailGeneration;
    state.detailSelected=id;
    state.current=null;
    var previous=byId('payout-current');
    if(previous)previous.remove();
    function selected() {
      return valid(generation,bound) && read===state.detailGeneration && state.detailSelected===id && (!operation||currentOperation(operation));
    }
    return bound.request('/payouts/read/'+id+'/detail',{}).then(function(data) {
      if(!selected())return;
      if(data.request_id!==id)throw new Error();
      state.current=ownerRow(data);
      render();
    }).catch(function(e) { if(selected())error(safeError(e)); });
  }
  function persist(record){if(!guard())return false;if(state.pending||!recovery.write(state.partition,record)){state.storageBlocked=true;render();error(c().storage);return false;}state.pending=record;state.receipt=null;return true;}
  function saveRequisites(r){
    if(state.busy||!guard()||!can('store_requisites')||state.pending)return;
    var form=byId('payout-secret-form');
    if(!form||!byId('payout-accept').checked||!form.reportValidity()){
      error(c().required);
      return;
    }
    var key=recovery.newKey();
    if(!key||!money.available()){error(c().key);return;}
    var record=Object.freeze({
      version:1,action:'StorePayoutRequisites',operation_key:key,
      requirements_id:r.requirements_id,document_id:r.document.document_id,
      document_hash:r.document.sha256
    });
    if(!persist(record))return;
    var details={};
    r.required_fields.forEach(function(name){
      var input=form.elements.namedItem(name);
      if(!input.disabled)details[name]=input.value;
    });
    state.secret=details;
    var op=capture(record),payload={
      operation_key:key,requirements_id:r.requirements_id,
      accepted_terms_reference:r.terms_reference,
      accepted_document_id:r.document.document_id,
      accepted_document_hash:r.document.sha256,accepted:true,details:details
    };
    state.busy=true;
    screen.setAttribute('aria-busy','true');
    screen.querySelectorAll('button:not([data-umc-back]),input,select').forEach(function(n){n.disabled=true;});
    sync();
    op.bound.request('/payouts/requisites',payload).then(function(result){
      if(currentOperation(op))acceptReceipt(op,record.action,result);
    }).catch(function(e){
      if(currentOperation(op)){
        state.lastError=safeError(e);
        if(e.status===409)state.refreshAfter=true;
      }
    }).finally(function(){
      Object.keys(details).forEach(function(k){delete details[k];});
      payload.details=null;
      form.querySelectorAll('[data-payout-secret]').forEach(function(n){n.value='';});
      form.remove();
      if(state.secret===details)state.secret=null;
      if(currentOperation(op)){
        clearSecrets();
        state.busy=false;
        render();
        if(state.lastError){error(state.lastError);state.lastError=null;}
        if(state.refreshAfter){state.refreshAfter=false;refresh();}
      }
    });
  }
  function amountConflict(code) {
    return code==='payout_full_balance_required'||code==='payout_available_insufficient';
  }
  function refreshBalance(generation,bound) {
    if(!valid(generation,bound))return;
    state.context=null;
    var request=refresh(),current=state.generation;
    return request.then(function(){
      if(valid(current,bound)&&state.context&&state.step==='home'&&!state.pending)error(c().balanceChanged);
    });
  }
  function previewAmount(){
    if(state.busy||!guard()||!newAllowed()||!state.selected)return;
    var amount=fullAmount();
    if(!amount)return;
    var tuple=Object.freeze({
      actor_id:state.partition.actor_id,platform:state.partition.platform,
      requisites_id:state.selected.requisites_id,amount_minor:amount,
      currency:'RUB',reviewGeneration:++state.reviewGeneration
    });
    var generation=state.generation,bound=state.bound,changed=false;
    state.previewToken=tuple;
    state.busy=true;
    render();
    sync();
    bound.request('/payouts/read/reserve-preview',{
      requisites_id:tuple.requisites_id,amount_minor:amount,currency:'RUB'
    }).then(function(result){
      if(!valid(generation,bound)||state.previewToken!==tuple||tuple.reviewGeneration!==state.reviewGeneration||
        state.step!=='amount'||!state.selected||state.selected.requisites_id!==tuple.requisites_id||fullAmount()!==amount)return;
      if(result.can_reserve===true&&result.amount_minor===amount&&result.currency==='RUB'){
        state.review=tuple;
        setStep('review');
      }else if((result.blockers||[]).some(amountConflict)){
        changed=true;
      }else state.lastError=safeError({message:(result.blockers||[])[0]});
    }).catch(function(e){
      if(valid(generation,bound)&&state.previewToken===tuple){
        state.lastError=safeError(e);
        if(e.status===409)state.refreshAfter=true;
      }
    }).finally(function(){
      if(!valid(generation,bound)||state.previewToken!==tuple)return;
      state.previewToken=null;
      state.busy=false;
      if(changed)return refreshBalance(generation,bound);
      render();
      if(state.lastError){error(state.lastError);state.lastError=null;}
      if(state.refreshAfter){state.refreshAfter=false;refresh();}
    });
  }
  function reserveNew(){if(state.busy||!guard()||!newAllowed()||!state.review||!state.selected)return;var tuple=state.review;if(tuple.reviewGeneration!==state.reviewGeneration||tuple.actor_id!==state.partition.actor_id||tuple.platform!==state.partition.platform||tuple.requisites_id!==state.selected.requisites_id||fullAmount()!==tuple.amount_minor)return;var key=recovery.newKey();if(!key){error(c().key);return;}var record=Object.freeze({version:1,action:'RequestPayout',operation_key:key,requisites_id:tuple.requisites_id,amount_minor:tuple.amount_minor,currency:'RUB'});if(!persist(record))return;state.review=null;sendReserve(record);}
  function sendReserve(record){
    if(state.busy||!guard()||!recovery.equal(state.pending,record))return;
    var op=capture(record),changed=false;
    if(!currentOperation(op))return;
    state.busy=true;
    render();
    var payload={operation_key:record.operation_key,requisites_id:record.requisites_id,
      amount_minor:record.amount_minor,currency:record.currency};
    op.bound.request('/payouts/request',payload).then(function(result){
      if(currentOperation(op))acceptReceipt(op,record.action,result);
    }).catch(function(e){
      if(!currentOperation(op))return;
      // Only a definitive rejection under the wallet lock can end this attempt.
      // Unknown results retain their exact key and amount for recovery.
      if(e.status===409&&amountConflict(e.message))changed=true;
      else {
        state.lastError=safeError(e);
        if(e.status===409)state.refreshAfter=true;
      }
    }).finally(function(){
      if(!currentOperation(op))return;
      state.busy=false;
      if(changed&&!state.receipt){
        if(recovery.clear(op.partition,record)){
          state.pending=null;
          return refreshBalance(op.generation,op.bound);
        }
        state.lastError=c().storage;
      }
      render();
      if(state.lastError){error(state.lastError);state.lastError=null;}
      if(state.refreshAfter){state.refreshAfter=false;refresh();}
    });
  }
  function open(){var previous=document.querySelector('.screen.active');if(previous&&previous!==screen)state.returnScreen=previous.id;clearSecrets();if(state.bound)state.bound.dispose();state.generation++;state.reviewGeneration++;state.bound=bridge.createRequestContext();state.context=null;state.partition=null;state.pending=null;state.receipt=null;state.current=null;state.rows=[];state.masks=[];state.owned=new Set();state.busy=false;setStep('home');bridge.showScreen(screen.id);refresh();focusHeading();}
  var partner=document.getElementById('screen-partner');if(partner){var entry=button(c().title,null,open);entry.dataset.payoutsOpen='';var heading=partner.querySelector('h1');heading.insertAdjacentElement('afterend',entry);}
  function ready(){document.querySelectorAll('[data-payouts-open]').forEach(function(n){n.textContent=c().title;});var params=new URLSearchParams(location.search),views=params.getAll('view');if(views.length===1&&views[0]==='payouts'&&!['assignment','assignment_id','selection','selection_id'].some(function(k){return params.has(k);})&&window.__umcAppReady)open();}
  document.addEventListener('umc:app-ready',ready);
  document.addEventListener('umc:screen-change',function(event){if(event.detail&&event.detail.screen!=='screen-payouts'&&state.bound)invalidate();});
  window.addEventListener('pagehide',invalidate);
  document.addEventListener('visibilitychange',function(){if(document.hidden){clearSecrets();state.review=null;state.reviewGeneration++;if(state.step==='terms'||state.step==='review'||state.step==='amount')setStep('home');if(active())render();}if(state.bound&&!state.bound.isCurrent())invalidate();});
  window.addEventListener('focus',function(){if(state.bound&&!state.bound.isCurrent())invalidate();});
  function resumeFromAdmin(){bridge.showScreen(screen.id);open();}
  window.UMCPayouts=Object.freeze({open:open,resumeFromAdmin:resumeFromAdmin});if(window.__umcAppReady)ready();
})();
