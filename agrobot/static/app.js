'use strict';
// Ключ существует лишь в памяти текущей вкладки, включая запросы отмены при её закрытии.
const studioSession=uuid();
const $ = selector => document.querySelector(selector);
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]));
const enc = id => {
  const value=String(id);
  if(!value||value==='.'||value==='..')throw Error('Недопустимый идентификатор.');
  return encodeURIComponent(value);
};
const icon = name => name ? `<svg class="ico" aria-hidden="true"><use href="#${name}"/></svg>` : '';
const button = (act, label, glyph='', id='', css='', attributes='') =>
  `<button type="button" class="btn ${css}" data-act="${act}" data-id="${esc(id)}" ${attributes}>${icon(glyph)}${esc(label)}</button>`;
const add = (kind, label) => button(kind,label,'plus','','small');
const remove = (kind,id) => button(kind,'Удалить','close',id,'danger small flat');
const empty = (title, hint='', action='', glyph='file') => `<div class="empty">
  <span>${icon(glyph)}</span><strong>${esc(title)}</strong>${hint?`<p>${esc(hint)}</p>`:''}${action}</div>`;
const panel = (title, body, note='', actions='') => `<section class="panel">
  <div class="row lead"><div><h2>${esc(title)}</h2>${note?`<p class="hint">${esc(note)}</p>`:''}</div>${actions}</div>${body}</section>`;
const pill = (text, tone='') => `<span class="pill ${tone}">${esc(text)}</span>`;
const tags = {
  window:'Вне рабочего окна',cross_campaign:'Пауза между кампаниями',attempt_limit:'Лимит попыток', 
  held:'Удерживается',admitted:'Допущено',blocked_contact:'Запрет звонка',pause:'Пауза',late:'Срок истёк',
  draft:'Черновик', active:'Активно', running:'В работе', completed:'Завершено', done:'Готово',
  complete:'Завершить', answered:'Ответили', no_answer:'Нет ответа', busy:'Занято', paused:'На паузе',
  pending:'Ожидает', ready:'Готово', failed:'Ошибка', accepted:'Принято', duplicate:'Дубликат',
  error:'Ошибка', blocked:'Запрещено', queued:'В очереди', cancelled:'Отменено', canceled:'Отменено',
  retry:'Повторить', callback_evening:'Вечером', schedule_date:'На дату', manager_review:'Разбор',
  refused_non_target:'Не подходит',refused_do_not_call:'Больше не звонить',
  non_target:'Не подходит', do_not_call:'Больше не звонить', unknown:'Неизвестно',
  connected:'Соединение', reserved:'Резерв', dialing:'Набор', ringing:'Гудки', talking:'Разговор',
  conversation:'Разговор', waiting:'Ожидание', reconciling:'Сверка', overdue:'Просрочено',
  missing:'Не заполнено', unavailable:'Недоступно', processing:'Готовится', preparing:'Готовится',
  user:'Собеседник', caller:'Собеседник', assistant:'Менеджер', robot:'Менеджер', agent:'Менеджер',
  inbound:'Входящая', outbound:'Исходящая', published:'Опубликовано', refused:'Отказ',
  read:'Чтение', write:'Запись', ok:'Выполнено', confirmed:'Подтверждено', applied:'Применено',
  manager:'Менеджер', campaign:'Кампания', run:'Запуск', owner:'Владелец', contact_locked:'Номер занят',
  wait:'Ожидание', idle:'Нет запусков', initial:'Первичный контакт', allowed:'Разрешено', dial:'Набор',
  stopped:'Остановлено', protected:'Мощность защищена', technical_error:'Технический сбой',
  manager_paused:'Менеджер на паузе', campaign_paused:'Кампания на паузе', run_paused:'Запуск на паузе',hold:'Удержание',reconciliation:'Нужна сверка',active_attempt:'Идёт попытка',manager_changed:'Смена менеджера',
  oats:'Линия ОАТС', compute:'Голосовые вычисления',customer:'Собеседник', platform:'Платформа', voice:'Голосовые вычисления', did:'Исходящий номер', profile:'ОАТС',
  created:'Создано',started:'Запущено',updated:'Обновлено',rejected:'Отклонено',invalid:'Ошибка в данных',skipped:'Пропущено',
  prices:'Проверка цен',availability:'Проверка наличия',in:'Входящая',out:'Исходящая',operator:'Собеседник',
  pause_minutes:'Пауза между звонками',cross_campaign_minutes:'Между кампаниями',capacity:'Лимит мощности',resource_limit:'Нет свободных ресурсов',
  allowed_now:'Сейчас разрешено',attempts_exhausted:'Попытки исчерпаны',scheduled:'Запланировано',locked:'Заблокировано',
  hold_for_review:'Требуется проверка',admit:'Допустить',deny:'Отказать',rescheduled:'Перенесено',released:'Освобождено',
  no_attempt:'Попытки не было',none:'Нет',stop:'Остановить',keep:'Сохранить',started_at:'Начало',
  eq:'Равно',is_null:'Не заполнено',any_null:'Не заполнено в одной из строк',empty_array:'Нет позиций',
  string:'Текст',number:'Число',enum:'Список',boolean:'Да или нет',datetime:'Дата и время','array<object>':'Таблица позиций',
  offer:'Предложение', retry_busy:'Повтор при занятости', retry_no_answer:'Повтор при недозвоне'
};
const word = v => v==='catalogue'?'Поиск в справочниках':Object.hasOwn(tags,v) ? tags[v] : v;
const stage = v => pill(word(v ?? '—'),['failed','blocked','error','overdue','do_not_call','refused_do_not_call'].includes(v)?'red':
  ['active','running','completed','accepted','answered','ready','applied','published'].includes(v)?'green':'');
const query = new URLSearchParams(location.search);
const pages = [['team','Менеджеры и кампании','ИИ-менеджеры и кампании'],['phone','Телефония и очередь'],
  ['board','Воронка и отказы','Воронка, таблицы и база отказов'],['time','Журнал звонков']];
const root = $('#workspace'), modal = $('#dialog'), notice = $('#notice');
const S = {tree:null, page:[0,1,2,3].includes(Number(query.get('screen'))-1)?Number(query.get('screen'))-1:0,
  manager:null,c:null,p:null,tab:'dialogue',queue:null,dirty:false,run:'',filters:{},mode:'home',
  rows:[],refusals:[],attempts:[],selected:[],docs:[],example:null,checked:new Set(),scope:'campaign'};
const campaign = suffix => `/campaigns/${enc(S.c.id)}${suffix}`;
const tpl = k => k==='blank'?'С чистого листа':k==='rental'?'Прокат':k==='agro'?'Агро':k;
const list = x => Array.isArray(x)?x:[];
const names = {
  stock:'Свободно сейчас',catalog_id:'Каталог',link:'Ссылка',request_id:'Запрос',category:'Категория',basis_label:'Условия поставки',commercial:'Коммерческий источник',crop:'Культура',price:'Цена',document_id:'Документ',locator:'Строка источника',
  resource:'Продукция',period:'Период',vat:'НДС',valid_from:'Действует с',valid_until:'Действует до',owner_id:'Владелец',knowledge_version:'Версия базы знаний',
  session_id:'Сеанс',manager_version:'Версия профиля',model:'Модель',blocks:'Настройки',profile:'Профиль',delivery:'Телефония',
  actions:'Действия',dialogue:'Диалог',schema:'Структура карточки',funnel:'Воронка',knowledge_base:'База знаний',role:'Роль',goal:'Цель',script:'Сценарий',
  mode:'Режим',subject:'Тема',individual_required:'Индивидуальный сценарий',label:'Подпись',options:'Варианты',when:'Условие',op:'Сравнение',rule_id:'Код правила',
  busy_rule_id:'Правило при занятости',refusal_routes:'Маршруты отказа',positions_field:'Таблица позиций',position:'Должность',voice:'Голос',
  language:'Язык',timezone:'Часовой пояс',style:'Стиль',pace:'Темп',pronunciation:'Произношение',instructions:'Инструкции',
  limit:'Предел',weight:'Вес в очереди',dids:'Разрешённые номера',did:'Исходящий номер',default_did:'Основной номер',skills:'Навыки',skill:'Навык',
  days:'Дни',window_start:'Начало рабочего окна',window_end:'Конец рабочего окна',evening_start:'Начало вечера',busy_policy:'Если занято',
  busy_minutes:'Повтор при занятости, мин',no_answer_minutes:'Повтор при недозвоне, мин',attempt_limit:'Лимит попыток',outcome:'Итог',
  direction:'Направление',replaces:'Исправляет',recording:'Запись',refusal_id:'Отказ',call_id:'Звонок',tool_call_id:'Обращение к инструменту',
  warnings:'Предупреждения',result:'Результат',revision:'Редакция',turn_count:'Пар реплик',speaker:'Участник',audio_start_ms:'Начало записи, мс',
  audio_end_ms:'Конец записи, мс',field:'Поле',parameters:'Параметры',params:'Параметры',target:'Цель',start_char:'Начало цитаты',end_char:'Конец цитаты',
  resource_key:'Ресурс',priority:'Приоритет',failure_count:'Неудачных уточнений',required:'Обязательно',reason_code:'Основание',
  admissions:'Журнал решений',line_status:'Состояние линии',scheduled_at:'Плановое время',
  deadline:'Крайний срок',protected:'Защищено',at_risk:'Под риском',conflict_at:'Конфликт',settings_version:'Версия настроек',
  spent_before:'Затрачено до решения',spent_after:'Затрачено после решения',name:'Название',type:'Тип',version:'Версия',manager_id:'Менеджер',campaign_id:'Кампания',
  fields:'Поля',items:'Позиции',contact_id:'Контакт',run_id:'Запуск',attempt_id:'Попытка',item_id:'ID позиции',
  technical_status:'Статус связи',business_outcome:'Итог',next_action:'Следующее действие',stage:'Этап',refusal_status:'Статус отказа',
  enterprise:'Предприятие',urgent:'Срочно',incomplete:'Неполно',status:'Статус',reason:'Причина',body:'Содержание',
  phone:'Телефон',line_id:'Линия',occurred_at:'Время',started_at:'Начало',ended_at:'Окончание',
  callback_at:'Перезвонить',checked_at:'Проверено',next_check_at:'Проверить задание',
  dial_not_before:'Набор не ранее',source:'Источник',sources:'Источники',previous:'Прежнее значение',current:'Сейчас',
  old:'Было',new:'Стало',before:'До',after:'После',value:'Значение',unit:'Единица',evidence:'Доказательство',
  quote:'Цитата',changes:'Изменения',scope:'Область',trigger:'Условие',why:'Причина',text:'Текст',question:'Вопрос',
  dialogue:'Диалог',funnel:'Воронка',actions:'Инструменты',delivery:'Доставка',schema:'Схема',
  voice:'Голос',timezone:'Часовой пояс',knowledge_base:'База знаний',rule_id:'Правило',role:'Роль',goal:'Цель',
  script:'Сценарий',profile:'Профиль',dids:'Номера',limit:'Лимит',skills:'Навыки',label:'Подпись',id:'ID',
  did:'Исходящий номер',manager_version:'Версия менеджера',published_version:'Версия публикации',
  line_events:'События на линии',run_version:'Версия запуска',snapshot_id:'Версия настроек',phone_e164:'Номер телефона',
  activity:'Состояние контакта',axes:'Четыре оси',tables:'Таблицы',
  receipt:'Квитанция',clock:'Время',decision:'Решение',limiter:'Ограничитель',basis:'Основание',
  note:'Комментарий',due_at:'Срок',state:'Состояние',job_id:'Задание',plan_version:'Версия плана',
  source_id:'Источник',tool_id:'Инструмент',external_id:'Внешний ID',at_ms:'Время, мс',
  start_ms:'Начало, мс',end_ms:'Конец, мс',at:'Отметка времени',event_id:'Событие',kind:'Тип',compatible:'Совместимо',
  utterance_id:'Реплика',track_id:'Дорожка',turn_id:'Ход разговора',key:'Ключ',organization:'Организация',
  scenario:'Сценарий',tables_count:'Число таблиц',tools:'Инструменты',identity:'Представление',
  required_before_call:'До звонка',ask_in_call:'Спросить',required_for_completion:'Полный результат',
  before_call:'До звонка',ask:'Выяснить',missing:'Не заполнено',can_call:'Можно звонить',complete:'Заполнено',
  stages:'Этапы',rules:'Правила',triggers:'Следующие действия',fragment:'Фрагмент',branches:'Ветки разговора',
  objections:'Возражения',recording_state:'Запись',config_version:'Версия настроек',card_version:'Версия карточки'};
const zone = () => S.c?.blocks.delivery.timezone || S.p?.timezone || 'UTC';
function date(value) {
  if(!value) return '—';
  try {
    return new Intl.DateTimeFormat('ru-RU',{timeZone:zone(),day:'2-digit',month:'2-digit',year:'numeric',
      hour:'2-digit',minute:'2-digit',second:'2-digit',timeZoneName:'short'}).format(new Date(value));
  } catch {return value;}
}
const translatedKeys=new Set(['decision','kind','status','technical_status','state','scope','limiter','reason','basis','speaker','direction',
  'op','next_action','type','refusal_status','activity','skill','skills','recording_state','outcome','mode','business_outcome']);
function details(data,depth=0,property='') {
  if (data===undefined) return '—';
  if (data===null) return '<span class="muted">Не указано</span>';
  if (typeof data==='boolean') return data?'Да':'Нет';
  if (typeof data!=='object') return esc(typeof data==='string' && /^\d{4}-\d\d-\d\dT\d\d:/.test(data)?date(data):translatedKeys.has(property)?word(data):data);
  if(depth>10) return 'Слишком глубокая вложенность';
  if(Array.isArray(data))return data.length?data.map(x=>`<div class="value">${details(x,depth+1,property)}</div>`).join(''):'Нет записей';
  const entries = Object.entries(data).filter(([k])=>!/password|authorization|cookie|secret|token|api[_-]?key/i.test(k));
  return entries.length?`<dl>${entries.map(([key,v])=>`<dt>${esc(Object.hasOwn(names,key)?names[key]:key)}</dt><dd>${details(v,depth+1,key)}</dd>`).join('')}</dl>`:'Нет данных';
}
function table(headers, rows,cl='') {
  return `<div class="scroll"><table class="${cl}"><thead><tr>${headers.map(h=>`<th scope="col">${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(row=>`<tr>${row.map(cell=>`<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
function options(choices,value) {
  return choices.map(c=>{
    const [v,label] = Array.isArray(c)?c:[c,c];
    return `<option value="${esc(v)}"${String(v)===String(value??'')?' selected':''}>${esc(label)}</option>`;
  }).join('');
}
const box = (text, html, cls='')=>`<label class="control ${cls}"><span>${esc(text)}</span>${html}</label>`;
const input = (label,name,value='',type='text',attrs='',cl='')=>box(label,`<input name="${esc(name)}" type="${type}" value="${esc(value)}" ${attrs}>`,cl);
const select = (label,name,opts,v='',attrs='',cl='')=>box(label,`<select name="${esc(name)}" ${attrs}>${options(opts,v)}</select>`,cl);
const get = path=>path.split('.').reduce((obj,key)=>obj?.[key],S);
function set(path,value) {
  const keys=path.split('.'),key=keys.pop();
  if(!['c','p','example','docs','pairs'].includes(keys[0])||[...keys,key].some(k=>['constructor','prototype','__proto__'].includes(k)))throw Error('Недопустимый ключ');
  const obj=keys.reduce((o,k)=>o[k],S);
  obj[key]=value;
}
function field(path,label,type='text',choices=[],extra='',cls='') {
  let value=get(path);
  const a=`data-bind="${esc(path)}" data-kind="${type}" ${extra}`;
  if(type==='select')return select(label,path,choices,value,a,cls);
  if(type==='check')return `<label class="check"><input type="checkbox" ${a} ${value?'checked':''}> ${esc(label)}</label>`;
  if(type==='area')return box(label,`<textarea rows="4" ${a}>${esc(value)}</textarea>`,cls);
  if(type==='list')value=list(value).join(', ');
  return input(label,path,value,type==='list'?'text':type,a,cls);
}
const grid=(content,cls='')=>`<div class="grid ${cls}">${content}</div>`;
const tabs=(entries,value,act)=>`<div class="tabs">${entries.map(([id,text])=>button(act,text,'',id,
  id===value?'selected':'',`aria-pressed="${id===value}"`)).join('')}</div>`;
function wipeErrors(){$('#ed-error')?.replaceChildren();notice.hidden=true; $('#dialog-error')?.replaceChildren();}
let timer, busy=false;
let voiceURL=null, currentTurn=null;
function releasePreview(){
  if(voiceURL){URL.revokeObjectURL(voiceURL);voiceURL=null;}
}
function voiceField(){
  const studio=S.tree.studio, voices=list(studio?.voices);
  if(!studio?.tts)return field('p.voice','Голос');
  const unknown=voices.includes(S.p.voice)?[]:[['','Выберите доступный голос']];
  return field('p.voice','Голос','select',[...unknown,...voices],'required');
}
function profileVoice(){
  if(!S.tree.studio?.tts)return '<p class="hint">Проверка голоса доступна, когда на сервере подключён локальный синтез речи.</p>';
  return `<div class="studio"><p class="hint">Сохраните профиль, введите фразу и прослушайте голос без звонка. Для проверки диалога откройте «Проверка» в опубликованной кампании.</p><form id="voice-form" class="inline">
    ${input('Фраза для прослушивания','text','','text','maxlength="300" placeholder="Введите до 300 символов"')}
    <button type="submit">${icon('wave')} Прослушать</button></form>
    <div role="status" id="studio-status"></div><div id="preview-audio"></div></div>`;
}

let priceGrant=null, priceTimer;
function priceContext(p){
  const c=S.c;
  return !!(c&&S.page===0&&S.tab==='simulate'&&S.tree.studio?.llm&&c.template==='agro'&&
    p.campaign_id===c.id&&p.manager_id===S.manager.id&&p.config_version===c.published_version&&
    p.manager_version===c.published_manager_version&&p.source_id===c.published_source_id&&
    p.knowledge_version===c.knowledge_version&&p.knowledge_version===c.published_knowledge_version);
}
const currentPriceGrant=()=>priceGrant&&priceContext(priceGrant)&&Date.parse(priceGrant.expires_at)>Date.now();
function priceStatus(){
  if(!S.tree.studio?.llm||!S.tree.studio?.tts||S.c?.blocks.dialogue.collect||S.c?.template!=='agro')return '';
  const c=S.c;
  const note=!c.published_source_id?'В сценарии укажите источник цен и опубликуйте кампанию.':
    c.published_knowledge_version!==c.knowledge_version?'База знаний изменилась. Опубликуйте кампанию повторно.':'';
  if(currentPriceGrant()){
    const p=priceGrant;
    return `<div class="row"><div><strong>Прайс подтверждён · ${esc(p.source_id)}</strong>
      <p class="hint">База знаний ${esc(p.knowledge_version)} · до ${esc(date(p.expires_at))}</p></div>
      ${button('price-reset','Отозвать разрешение','close','','small')}</div>`;
  }
  return `<div class="row"><div><strong>Справочные цены${c.published_source_id?' · '+esc(c.published_source_id):''}</strong>
    <p class="hint">${esc(note||'Для ответа о стоимости проверьте коммерческий источник кампании. Без подтверждения менеджер не назовёт цену.')}</p></div>
    ${note?'':button('price-preview','Проверить прайс','file','','small')}</div>`;
}
function forgetPrices(){
  const grant=priceGrant;
  if(!grant)return;
  priceGrant=null;clearTimeout(priceTimer);
  S.history=[];
  const audio=$('#preview-audio audio');
  if(audio){audio.pause();audio.removeAttribute('src');}
  releasePreview();$('#preview-audio')?.replaceChildren();$('#conversation')?.replaceChildren();
  if($('#price-status'))$('#price-status').innerHTML=priceStatus();
  return grant;
}
async function revokePrices(warn=true){
  const grant=forgetPrices();
  if(!grant)return;
  try{
    const reply=await api('/campaigns/'+enc(grant.campaign_id)+'/prices/revoke','POST',
      {price_approval:grant.price_approval},false,AbortSignal.timeout(6000));
    if(!reply.revoked)throw Error();
  }catch{
    if(warn)throw Error('Разрешение удалено из вкладки. Сервер не подтвердил отзыв. Закройте стенд или дождитесь истечения срока.');
  }
}
function priceRows(rows){
  return table(['Культура','Цена','Условия','Срок действия'],rows.map(r=>[
    `<strong>${esc(r.resource)}</strong><small>${esc(r.period)} · ${esc(r.locator.replace(/^row:/,'строка '))}</small>`,
    `<strong>${esc(r.price)} ${esc(r.unit)}</strong>`,`${esc(r.vat)}<small>${esc(r.basis)}</small>`,
    `С ${esc(date(r.valid_from))}<small>До ${esc(date(r.valid_until))}</small>`]),'price-rows');
}
const priceKeys=['resource','period','price','unit','vat','basis','valid_from','valid_until','locator'];
function checkPrices(rows,approval){
  if(!currentPriceGrant()||approval!==priceGrant||!rows.length||
    !rows.every(r=>r.scope==='campaign'&&r.owner_id===approval.campaign_id&&r.commercial===true&&
      r.document_id===approval.source_id&&r.version===approval.knowledge_version&&
      approval.rows.some(v=>priceKeys.every(k=>v[k]===r[k]))))
    throw Error('Источник цен изменился или срок подтверждения истёк. Проверьте прайс заново.');
}
async function previewPrices(){
  const source_id=S.c.published_source_id;
  if(!source_id||S.c.published_knowledge_version!==S.c.knowledge_version)
    throw Error('Сначала назначьте и опубликуйте актуальный источник цен.');
  const data=await api(campaign('/prices/preview'),'POST',{config_version:S.c.published_version,source_id});
  if(typeof data.token!=='string'||!data.token||!priceContext(data)||!(Date.parse(data.expires_at)>Date.now())||!list(data.rows).length||
      !data.rows.every(r=>priceKeys.every(k=>r[k]!==undefined&&r[k]!==null)))
    throw Error('Нет действующего прайса для этой публикации. Обновите кампанию и проверьте источник.');
  dialog('Проверка прайса',`<p><strong>${esc(S.c.name)}</strong> · ${esc(source_id)} · база знаний ${esc(data.knowledge_version)}</p>
    <p class="hint">Публикация ${esc(data.config_version)} · профиль ${esc(data.manager_version)}. Подтвердите до ${esc(date(data.expires_at))}.</p>
    ${priceRows(data.rows)}
    <p>Разрешение действует только в этой проверке и сбрасывается при выходе. Подтверждение начнёт новый диалог.</p>
    <label class="check"><input type="checkbox" required name="confirm_price"> Разрешаю назвать эти цены и условия в ответе менеджера</label>`,
    'Подтвердить прайс',async form=>{
      if(!form.has('confirm_price')||!priceContext(data)||!(Date.parse(data.expires_at)>Date.now()))
        throw Error('Подтвердите действующий источник заново.');
      const confirmed=await api(campaign('/prices/confirm'),'POST',{token:data.token,confirm:true});
      if(!confirmed.price_approval||!priceContext(confirmed)||!(Date.parse(confirmed.expires_at)>Date.now())||
          list(confirmed.rows).length!==data.rows.length||
          !data.rows.every((row,i)=>priceKeys.every(k=>row[k]===confirmed.rows[i]?.[k])))
        throw Error('Сервер не подтвердил этот прайс. Обновите данные и повторите проверку.');
      priceGrant={...confirmed,rows:data.rows};
      const active=priceGrant;
      priceTimer=setTimeout(()=>{
        if(priceGrant!==active)return;
        forgetPrices();flash('Срок разрешения истёк. Подтвердите действующий прайс заново.');
      },Math.max(0,Date.parse(active.expires_at)-Date.now()));
      S.history=[];$('#conversation').replaceChildren();releasePreview();$('#preview-audio').replaceChildren();
      $('#price-status').innerHTML=priceStatus();
      modal.close();$('#dialogue-form textarea').focus();
    });
}


const stockMode=()=>!S.c?.blocks.dialogue.collect&&S.tree?.studio?.stock===true&&S.c?.template==='rental';
const stockReady=()=>stockMode()&&S.c.stock_ready===true&&!!S.c.stock_catalog_id&&!!S.c.published_version;
function rentalControl(){
  return S.rental?'<p class="hint">Карточка собирается из реплик. Чтобы начать заново, очистите диалог.</p>':
    `<label class="check"><input type="checkbox" id="rental-track"> Вести карточку проката по диалогу</label>
    <p class="hint">Начните с проверки наличия. Для каждой следующей модели разрешите новую проверку.
    Срок аренды назовите в беседе, например укажите модель и число дней.</p>`;
}
function rentalCard(){
  const rental=S.rental;
  if(!rental)return '';
  const items=list(rental.card.items),current=items.find(r=>r.item_id===rental.pending_item_id);
  const values=items.map((item,i)=>{
    const source=rental.sources.find(s=>s.item_id===item.item_id);
    const term=rental.terms[item.item_id],attempts=list(rental.clarifications[item.item_id]);
    return `<article class="rental-item" data-item-id="${esc(item.item_id)}"><div class="row"><strong>${i+1}. ${esc(item.model)}</strong>
      ${pill(source.stock>0?'Было свободно · '+source.stock+' шт.':'Не было в наличии')}</div>
      <p class="hint">Проверено <time class="rental-checked" datetime="${esc(source.checked_at)}">${esc(date(source.checked_at))}</time></p>
      <dl><dt>Срок, дней</dt><dd class="rental-days">${item.days==null?'Не указан':esc(item.days)}</dd>
      <dt>Получение</dt><dd>${item.pickup?esc(date(item.pickup)):'Не указано'}</dd>
      <dt>Неудачных уточнений</dt><dd class="rental-failures">${esc(rental.by_item[item.item_id])}</dd></dl>
      ${term?`<details class="rental-term" data-turn-id="${esc(term.turn_id)}"><summary>Источник срока</summary>
        <p>Вы · <q>${esc(term.quote)}</q></p><small>Реплика ${esc(term.turn_id)}</small></details>`:''}
      ${attempts.length?`<details class="rental-clarifications"><summary>История уточнений · ${attempts.length}</summary>
        ${attempts.map(({question_id,answer_id},index)=>{
          const pair=rental.proofs.get(answer_id);
          return `<div class="rental-pair" data-question-id="${esc(question_id)}" data-answer-id="${esc(answer_id)}">
          <strong>Уточнение ${index+1}</strong>
          <p>Менеджер · <q>${esc(pair.question)}</q></p><small>Вопрос ${esc(question_id)}</small>
          <p>Вы · <q>${esc(pair.answer)}</q></p><small>Ответ ${esc(answer_id)}</small></div>`;
        }).join('')}</details>`:''}
      <details class="rental-stock"><summary>Источник наличия</summary>${details(source)}</details></article>`;
  }).join('');
  return `<div class="row"><h3>Карточка из диалога</h3><span id="rental-stage">${stage(rental.stage)}</span></div>
    <div class="grid">${values}</div>
    ${current?`<p><strong>Уточняется срок</strong> · ${esc(current.model)}</p>`:''}
    ${rental.card.available==null?'<p>Остатки требуют повторной проверки. Для обновления назовите каждую модель и разрешите обращение к складу.</p>':''}
    <p>Доставка · ${rental.card.delivery_needed==null?'Не указано':rental.card.delivery_needed?'Да':'Нет'}.
    ${rental.next_action?'Дальше · '+esc(word(rental.next_action))+'.':''}</p>
    <details><summary>Решение по опубликованным правилам</summary>
      ${details({rule_id:rental.rule_id,urgent:rental.urgent,failure_count:rental.failures})}</details>
    <p class="hint">Учебная карточка. Остатки указаны на момент проверки. Брони и записи в журнале звонков нет. Источники и уточнения видны до очистки диалога или выхода из проверки. Ручная проверка ниже на карточку не влияет.</p>`;
}
function updateRental(rental){
  S.rental=rental;
  if($('#rental-card'))$('#rental-card').innerHTML=rentalCard();
  if($('#rental-control'))$('#rental-control').innerHTML=rentalControl();
}
function acceptRental(rental,text,answer){
  const prior=S.rental,previous=S.history.at(-1),rid=answer.request_id;
  const fail=()=>{throw Error('Источник карточки не соответствует диалогу. Очистите беседу и начните заново.');};
  if(!stockReady()||!rental?.session_id||!Number.isSafeInteger(rental.version)||rental.version<1||
      prior&&(rental.session_id!==prior.session_id||rental.version!==prior.version+1)||
      !Array.isArray(rental.card?.items)||!Array.isArray(rental.sources)||!rental.by_item||
      !rental.terms||!rental.clarifications)fail();
  const ids=new Set(),proofs=new Map();
  for(const item of rental.card.items){
    const id=item.item_id,term=rental.terms[id],old=prior?.terms[id],source=rental.sources.find(s=>s.item_id===id);
    if(!id||ids.has(id)||!item.model||!source||source.model!==item.model||source.catalog_id!==S.c.stock_catalog_id||
       !source.request_id||!source.tool_call_id||!Number.isInteger(source.stock)||source.stock<0||
       !Number.isFinite(Date.parse(source.checked_at))||!Number.isInteger(rental.by_item[id])||rental.by_item[id]<0)fail();
    ids.add(id);
    if(item.days==null){
      if(term||old)fail();
    }else if(!term||!Number.isInteger(item.days)||term.days!==item.days||
             (term.turn_id===rid?term.quote!==text:
              !old||old.turn_id!==term.turn_id||old.quote!==term.quote||old.days!==term.days))fail();
    // В историю модели по-прежнему уходят лишь три пары. На экране до сброса
    // карточки сохраняем только пары, адресованные сервером к конкретной позиции.
    const pairs=list(rental.clarifications[id]);
    if(pairs.length<rental.by_item[id])fail();
    for(const {question_id,answer_id} of pairs){
      let proof=prior?.proofs.get(answer_id);
      if(answer_id===rid&&question_id===previous?.request_id&&prior?.pending_item_id===id)
        proof={id,question_id,question:previous.assistant,answer:text};
      if(!proof||proof.id!==id||proof.question_id!==question_id||proofs.has(answer_id))fail();
      proofs.set(answer_id,proof);
    }
  }
  if(rental.sources.length!==ids.size||prior&&[...prior.proofs.keys()].some(id=>!proofs.has(id)))fail();
  updateRental({...rental,proofs});
}
function stockQuestion(){
  if(!stockMode())return '';
  if(!stockReady())return `<p class="hint" id="stock-status">${S.c.stock_catalog_id?'Опубликуйте кампанию с подключённым складом.':'Для проверки наличия настройте учебный склад на вкладке «Инструменты» и опубликуйте кампанию.'}</p>`;
  return `<div id="stock-status"><label class="check"><input type="checkbox" id="stock-check" name="check_stock">
    Проверить наличие на складе для этой реплики</label>
    <p class="hint">Назовите одну модель из каталога. Остаток проверяется сейчас, без бронирования и обещания выдачи.</p>
    <div id="rental-control">${rentalControl()}</div>
    ${button('stock-journal','Журнал проверок','time','','small flat')}</div>`;
}
function stockReceipt(rows){
  return table(['Модель','Свободно сейчас','Проверено'],rows.map(r=>[
    esc(r.resource),r.stock>0?pill(r.stock+' шт.','green'):pill('Нет в наличии'),esc(date(r.checked_at))]),'stock-facts');
}
function checkStock(rows,authorized){
  if(!authorized||!stockReady()||rows.length!==1||
    !rows.every(r=>r.kind==='stock'&&r.catalog_id===S.c.stock_catalog_id&&r.tool_call_id&&r.request_id&&r.link&&
      Number.isFinite(Date.parse(r.checked_at))&&Number.isInteger(r.stock)&&r.stock>=0&&
      list(S.c.stock_items).some(i=>i.model===r.resource)))
    throw Error('Склад не подтвердил источник и модель для этой кампании. Обновите данные и повторите проверку.');
}
function stockTable(items){
  return table(['Модель','Категория','Единиц при подключении'],items.map(row=>[esc(row.model),esc(row.category),esc(row.stock)]),'stock-items');
}
function stockPanel(){
  if(!stockMode())return '';
  const c=S.c;
  return `<div id="stock-panel">${panel('Учебный склад проката',c.stock_catalog_id?
    `<div class="row">${stockReady()?pill('Опубликован','green'):pill('Ожидает публикации')}
      ${stockReady()?button('stock-journal','Журнал проверок','time','','small'):''}</div>
      ${stockTable(list(c.stock_items))}<p class="hint">${stockReady()?'Откройте «Проверка», разрешите чтение для конкретной реплики и спросите о модели.':
        'Опубликуйте кампанию, чтобы проверять наличие в диалоге.'}</p>`:
    `<p>Задайте модели и начальные остатки. После подтверждения в черновике появятся поле модели и подключение к каталогу.</p>
      <div class="actions">${button('stock-new','Настроить склад','plus','','small')}</div>`,
    'Отдельный локальный каталог этой кампании. Доступно только чтение текущих остатков. Бронирование отключено.')}</div>`;
}
function addStockLine(row={}){
  const area=$('#stock-list');
  if(area.children.length>=100)throw Error('Можно добавить не более 100 моделей.');
  const id=uuid();
  area.insertAdjacentHTML('beforeend',`<article class="stock-line" data-row="${esc(id)}">
    ${input('Модель','model',row.model||'','text','required maxlength="64" autocomplete="off"')}
    ${input('Категория','category',row.category||'','text','required maxlength="64" autocomplete="off"')}
    ${input('Свободно, шт.','stock',row.stock??'','number','required min="0" max="1000000" step="1"')}
    ${remove('stock-remove',id)}</article>`);
  area.lastElementChild.querySelector('input').focus();
}
function stockEditor(items=[{}]){
  if(!stockMode()||S.c.stock_catalog_id)throw Error('Откройте кампанию проката без подключённого склада.');
  if(S.dirty)throw Error('Сохраните изменения кампании перед настройкой склада.');
  dialog('Настройка учебного склада',`<p>Используйте учебные данные. Каждая модель должна иметь своё название. Нулевой остаток допустим.</p>
    <div id="stock-list"></div>${button('stock-add','Добавить модель','plus','','small')}`,
    'Проверить каталог',async(_,form)=>{
      const rows=Array.from(form.querySelectorAll('.stock-line'),el=>({
        model:el.querySelector('[name=model]').value.trim(),category:el.querySelector('[name=category]').value.trim(),
        stock:el.querySelector('[name=stock]').valueAsNumber
      }));
      if(!rows.length||rows.some(r=>!r.model||!r.category||!Number.isInteger(r.stock)||r.stock<0||r.stock>1000000))
        throw Error('Укажите модель, категорию и целое число единиц от 0 до 1 000 000.');
      const preview=await api(campaign('/stock/preview'),'POST',{version:S.c.version,items:rows});
      if(!preview.token||preview.campaign_id!==S.c.id||preview.version!==S.c.version||
         !(Date.parse(preview.expires_at)>Date.now())||list(preview.items).length!==rows.length||
         !rows.every((r,i)=>['model','category','stock'].every(k=>r[k]===preview.items[i]?.[k])))
        throw Error('Каталог не соответствует введённым строкам или версия кампании изменилась.');
      dialog('Подключение склада',`<p>Кампания «${esc(S.c.name)}» · черновик ${esc(preview.version)}</p>
        ${stockTable(preview.items)}
        <p>Проверьте начальные остатки. После подключения потребуется публикация. Зарезервировать технику через проверку нельзя.</p>
        <label class="check"><input name="confirm_stock" type="checkbox" required> Подключить этот каталог для чтения</label>
        <div>${button('stock-edit','Исправить строки','','','small flat')}</div>`,
        'Подключить к черновику',async data=>{
          if(!data.has('confirm_stock')||!(Date.parse(preview.expires_at)>Date.now()))
            throw Error('Повторите проверку и подтвердите подключение каталога.');
          const updated=await api(campaign('/stock/confirm'),'POST',{token:preview.token,confirm:true});
          if(updated.id!==S.c.id||!updated.stock_catalog_id||updated.stock_ready||updated.version<=S.c.version)
            throw Error('Сервер не подтвердил обновление черновика. Обновите кампанию.');
          await sameCampaign('tools');flash('Склад подключён к черновику. Опубликуйте кампанию.');
        });
      $('#dialog [data-act=stock-edit]').onclick=e=>{e.stopPropagation();stockEditor(rows);};
      return false;
    });
  for(const row of items)addStockLine(row);
}
async function stockJournal(){
  if(!stockReady())throw Error('Опубликуйте кампанию со складом.');
  const log=await api(campaign('/stock/journal'));
  if(log.catalog_id!==S.c.stock_catalog_id||log.campaign_id!==S.c.id)
    throw Error('Журнал относится к другому складу.');
  dialog('Журнал проверок склада',`<p>«${esc(S.c.name)}» · ${log.paused?'Работа склада приостановлена':'Локальный каталог'}</p>`+
    (log.requests?.length?table(['Модель','Операция','Ответ','Время'],log.requests.map(r=>[
      esc(r.resource),esc(r.purpose==='dialogue'?'Ответ менеджера':r.purpose==='voice'?'Сверка перед озвучиванием':word(r.kind)),esc(r.status===200?'Получен':r.status),esc(date(r.decided_at||r.received_at||r.finished_at))])):'<p>Проверок пока нет.</p>')+
    '<p class="hint">Перед озвучиванием менеджер повторно проверяет наличие.</p>');
}

const scenarioLabels={role:'Роль менеджера',goal:'Цель разговора',script:'Сценарий разговора',
  objections:'Ответ на возражение',branches:'Ветка разговора'};
const scenarioQuestions={role:'Какая у вас роль?',goal:'Какова цель разговора?',script:'С чего начнём?'};
function scenarioMode(){
  const active=S.rehearsal;
  return `<section id="rehearsal" class="${active?'rehearsing':''}">
    <div class="row"><strong>${active?'Репетиция · публикация '+esc(S.c.published_version):'Проверить настройки сценария'}</strong>
      ${button('rehearsal',active?'Вернуться к диалогу':'Репетиция сценария','','','small',`aria-pressed="${!!active}"`)}</div>
    ${active?`<p class="hint">Выберите вопрос или введите возражение либо условие ветки так, как оно записано в опубликованном сценарии.
      Для другой реплики менеджер использует сценарий разговора. Прайс, склад и внешние действия здесь отключены.</p>
      <div class="actions">${Object.entries(scenarioQuestions).map(([field,text])=>button('scenario-input',text,'',field,'small')).join('')}</div>`:
      '<p class="hint">Узнайте, как роль, цель и правила разговора влияют на ответ. Изменения черновика применяются после публикации.</p>'}
  </section>`;
}
function scenarioSource(turn){
  const source=turn.scenario;
  if(!source)return '';
  return `<details class="scenario-source" data-field="${esc(source.field)}">
    <summary>Источник · ${esc(scenarioLabels[source.field])}</summary>
    ${source.key?`<p>Условие · <b>${esc(source.key)}</b></p>`:''}
    <p>Текст настройки</p><blockquote>${esc(source.source_text)}</blockquote>
    <small>Публикация ${esc(source.config_version)} · Профиль ${esc(source.manager_version)}</small>
    <small>SHA-256 · <code>${esc(source.source_sha256)}</code></small></details>`;
}
async function checkScenario(answer,data){
  const error=()=>{throw Error('Источник ответа не совпал с опубликованной версией. Откройте кампанию заново.');};
  if(answer.manager_version!==data.manager_version||answer.dial!==false||answer.operations?.length!==0||
     answer.references?.length!==0||answer.items?.length!==0)error();
  const source=answer.scenario;
  if(answer.kind==='cancelled'&&!source)return;
  if(answer.kind!=='clarify'||!source||!Object.hasOwn(scenarioLabels,source.field)||
     source.campaign_id!==S.c.id||source.manager_id!==S.c.published_manager_id||
     source.manager_version!==data.manager_version||source.config_version!==data.config_version||
     typeof source.source_text!=='string'||!source.source_text.trim()||
     (['branches','objections'].includes(source.field)?!source.key:source.key!=null))error();
  const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(source.source_text));
  if(Array.from(new Uint8Array(digest),n=>n.toString(16).padStart(2,'0')).join('')!==source.source_sha256)error();
}
async function switchRehearsal(){
  if(!S.c?.published_manager_version||S.c.published_manager_id!==S.manager.id)
    throw Error('Обновите публикацию и откройте кампанию у назначенного менеджера.');
  if((S.history.length||priceGrant||S.rental||$('#dialogue-form textarea')?.value.trim())&&
    !confirm('При переключении текущие реплики и учебная карточка будут очищены, а доступ к прайсу отозван. Продолжить?'))return;
  if(priceGrant)await revokePrices();
  $('#preview-audio audio')?.pause();
  S.history=[];S.rental=null;S.rehearsal=!S.rehearsal;render();
  $('#rehearsal').scrollIntoView({block:'nearest'});
  $('#dialogue-form textarea').focus({preventScroll:true});
}
function collectionCard(c) {
  if(!c)return '';
  const latest=c.history.map((h,i)=>[h,i]).filter(([h,i])=>!c.history.slice(i+1).some(x=>JSON.stringify(x.address)===JSON.stringify(h.address)));
  return `<section class="entry" id="collection-card"><h3>Карточка разговора · ${esc(c.stage)}</h3>
    ${details(c.card)}${c.pending?'<p>Ожидает устной сверки</p>'+details(c.pending):''}
    ${c.status==='manager_review'?'<p>Требуется проверка менеджера</p>':''}
    ${c.status==='refused'?'<p>Дальнейшие звонки запрещены</p>':''}
    ${c.sources.length?'<h3>Данные из источников</h3>'+details(c.sources):''}
    ${c.selected?'<h3>Выбранный вариант</h3>'+details(c.selected):''}
    <details><summary>История и решение</summary>${details(c.history)}${details(c.decision)}</details>
    ${latest.length&&!['refused','manager_review'].includes(c.status)?select('Исправить значение','correction',[['','Продолжить разговор'],...latest.map(([h,i])=>[String(i),h.address.filter(Boolean).join(' / ')+' · '+h.value])]):''}
    </section>`;
}
function conversation(){
  return S.history.map((turn,i)=>`<article class="turn">
    <p><strong>Вы · </strong>${esc(turn.user)}</p><p><strong>${esc(S.manager.name)} · </strong>${esc(turn.assistant)}</p>
    <small>${esc(turn.model)} · Публикация ${esc(turn.config_version)} · Профиль ${esc(turn.manager_version)}</small>
    ${scenarioSource(turn)}${i===S.history.length-1?collectionCard(turn.collection):''}
    ${S.tree.studio?.tts&&turn.assistant.length<=300&&(!turn.collection?.sources?.length||i===S.history.length-1)&&(!list(turn.references).length||i===S.history.length-1)?button('speak-answer','Прослушать ответ','wave',i,'small') : ''}
    ${list(turn.warnings).length?`<h3>Предупреждения</h3>${details(turn.warnings)}`:''}
    ${list(turn.references).length||list(turn.items).length?`<details><summary>Позиции и источники</summary>${list(turn.references).length?(turn.references[0].kind==='stock'?stockReceipt(turn.references):priceRows(turn.references)):''}${details(turn.items)}${details(turn.references)}</details>`:''}
    </article>`).join('');
}
function dialoguePanel(){
  const studio=S.tree.studio||{};
  if(studio.campaign_test){
    const link=S.c.published_version ? `<a class="btn main" href="/campaign-test?campaign=${enc(S.c.id)}" target="_blank" rel="noopener">${icon('wave')}Открыть голосовой тест</a>` : '<p>Опубликуйте кампанию для проверки разговора.</p>';
    return panel('Проверка диалога',`<p>Голосовой тест и текстовые реплики используют опубликованный сценарий. Результаты сохраняются отдельно от очереди реальных звонков.</p>${link}`);
  }
  if(!studio.llm&&!studio.asr)return panel('Проверка диалога','<p>Сервер запущен без локальных голосовых моделей. Здесь можно проверить правила карточки. Для диалога откройте стенд с подключёнными моделями.</p>');
  const audio=studio.asr?`<div class="actions"><label class="filebutton">${icon('wave')} Распознать WAV
    <input type="file" id="studio-wav" accept=".wav,audio/wav"></label><span class="hint">Выберите учебный WAV без личных данных. Один канал, PCM 16 бит, до 30 с.</span></div>`:'';
  const ask=studio.llm?`<form id="dialogue-form">${box('Ваша реплика','<textarea name="text" rows="2" required maxlength="512"></textarea>')}${S.rehearsal?'':stockQuestion()}
    <div class="actions"><button type="submit" class="primary">Отправить реплику</button>
    ${button('cancel-dialogue','Отменить ответ','close','','danger','hidden')}
    ${button('clear-history','Очистить диалог','','','flat')}</div></form>`:'<p>Модель диалога не подключена.</p>';
  return panel('Проверка диалога',`<div class="studio">
    <p class="hint">Введите реплику${studio.asr?' или распознайте запись WAV':''}. ${studio.tts?'Под ответом появится кнопка «Прослушать ответ».':'Синтез речи отключён.'}</p>
    ${studio.llm?scenarioMode():''}
    <div id="price-status" aria-live="polite">${S.rehearsal?'':priceStatus()}</div>
    ${S.c.blocks.dialogue.collect?'<p class="hint">Начните со слова «Здравствуйте». Ответьте на вопрос или выберите поле карточки для исправления. Для новой строки ответьте «да», для завершения таблицы — «нет».</p>':''}
    <div id="conversation" aria-live="polite">${conversation()}</div>
    ${!S.rehearsal&&stockReady()?'<section id="rental-card" aria-live="polite">'+rentalCard()+'</section>':''}${audio}
    <div id="recognized"></div>${ask}<div role="status" id="studio-status"></div><div id="preview-audio"></div></div>`,
    'Локальный режим без звонков. Модели работают на сервере стенда по опубликованной версии кампании. В диалоге остаются три последние пары реплик.');
}
async function studioTask(message, fn){
  const status=$('#studio-status');
  const controls=[...root.querySelectorAll('.studio :is(button,input,textarea):not([data-act=cancel-dialogue]):enabled')];
  for(const el of controls)el.disabled=true;
  status.textContent=message;
  try {await fn();}
  finally{
    status.textContent='';
    for(const el of controls)el.disabled=false;
  }
}
async function previewVoice(text,turn){
  if(S.dirty&&!turn)throw Error('Сохраните профиль перед прослушиванием.');
  const priced=list(turn?.references),approval=priceGrant,stock=priced[0]?.kind==='stock';
  if(stock)checkStock(priced,turn===S.history.at(-1));
  else if(priced.length)checkPrices(priced,approval);
  if(!priced.length&&text.length>300)throw Error('Можно озвучить до 300 символов за раз.');
  await studioTask('Идёт синтез речи…',async()=>{
    releasePreview(); $('#preview-audio').replaceChildren();
    const context=turn?{campaign_id:S.c.id,config_version:turn.config_version,manager_version:turn.manager_version}:{};
    let result;
    if(turn?.collection?.sources?.length){
      result=await api(campaign('/collection/voice'),'POST',{request_id:turn.request_id,collection_id:turn.collection.session_id,
          collection_version:turn.collection.version,config_version:turn.config_version},true,AbortSignal.timeout(60000));
    }else if(stock){
      result=await api(campaign('/stock/voice'),'POST',{request_id:turn.request_id},true,AbortSignal.timeout(60000));
      checkStock(priced,turn===S.history.at(-1));
    }else if(priced.length){
      try{
        result=await api(campaign('/prices/voice'),'POST',{price_approval:approval.price_approval,request_id:turn.request_id},true,AbortSignal.timeout(60000));
        checkPrices(priced,approval);
      }catch(error){await revokePrices(false);throw error;}
    }else{
      result=await api('/managers/'+enc(S.manager.id)+'/voice','POST',
        {version:S.manager.version,...context,...(text?{text}:{})},true,AbortSignal.timeout(60000));
    }
    if(!result.type.startsWith('audio/')||result.size<=44)throw Error('Сервер не вернул звуковую запись.');
    const player=document.createElement('audio');
    voiceURL=URL.createObjectURL(result);
    player.src=voiceURL;player.controls=true;player.setAttribute('aria-label','Прослушать голос менеджера');
    player.onerror=()=>report(Error('Этот аудиофайл не удалось воспроизвести.'));
    $('#preview-audio').append(player);
    try{await player.play();}catch{player.focus();}
  });
}
async function transcribe(file){
  if(file.size>3000000||file.size<45)throw Error('Выберите WAV длительностью до 30 секунд и размером не более 3 МБ.');
  await studioTask('Идёт распознавание…',async()=>{
    const bytes=new Uint8Array(await file.arrayBuffer());
    if(String.fromCharCode(...bytes.slice(0,4))!=='RIFF'||String.fromCharCode(...bytes.slice(8,12))!=='WAVE')
      throw Error('Нужен файл WAV, PCM 16 бит, моно.');
    let wav='';
    for(let i=0;i<bytes.length;i+=0x6000)wav+=btoa(String.fromCharCode(...bytes.subarray(i,i+0x6000)));
    const result=await api(campaign('/transcribe'),'POST',{wav},false,AbortSignal.timeout(60000));
    if(!result.text?.trim())throw Error('Речь не распознана.');
$('#recognized').innerHTML=`<p><strong>${esc(result.model)}</strong> · ${esc(result.text)}</p>`+
      (result.review_required?`<div class="entry"><p>Исходная расшифровка · ${esc(result.raw_text)}</p>
        <p>Проверьте исправления по словарю и при необходимости отредактируйте реплику.</p>
        ${list(result.normalizations).map(edit=>`<p>${esc(edit.original)} → ${esc(edit.normalized)}</p>`).join('')}
        <label class="check"><input type="checkbox" id="accept-transcript"> Подтверждаю текст для отправки</label></div>`:'');
    const field=$('#dialogue-form textarea');
    if(field&&(!field.value.trim()||confirm('Заменить введённый текст распознанной репликой?'))){
      if(result.text.length<=512)field.value=result.text;
      else flash('Реплика длиннее 512 символов. Выберите фрагмент для диалога.');
    }
  });
}
async function sendTurn(text){
  if(!text.trim())throw Error('Введите реплику для менеджера.');
  const review=$('#accept-transcript');
  if(review&&!review.checked){review.focus();throw Error('Проверьте расшифровку и подтвердите отправляемый текст.');}
  if(priceGrant&&!currentPriceGrant()){
    await revokePrices(false);throw Error('Срок разрешения истёк. Проверьте прайс заново.');
  }
  const approval=priceGrant;
  const checkStockNow=stockReady()&&$('#stock-check')?.checked===true;
  const track=stockReady()&&$('#rental-track')?.checked===true;
  if(track&&!checkStockNow)throw Error('Для начала карточки разрешите проверку склада для этой реплики.');
  if(S.rehearsal&&(approval||checkStockNow||track||S.rental))throw Error('Завершите проверку справочных данных.');
  if(approval||stockMode()||S.rehearsal){$('#preview-audio audio')?.pause();releasePreview();$('#preview-audio').replaceChildren();}
  const request_id=uuid(),turn=currentTurn={request_id,discard:false,controller:new AbortController()};
  const cancel=$('[data-act=cancel-dialogue]');
  cancel.hidden=false;cancel.disabled=false;
  const record=S.history.at(-1)?.collection, change=$('#collection-card select[name=correction]')?.value;
  const data={text:text.trim(),config_version:record?.config_version??S.c.published_version,request_id,
    ...(record?{collection_id:record.session_id,collection_version:record.version}:{}),
    ...(change?{correction:record.history[Number(change)].address}:{}),
    ...(S.rehearsal?{rehearsal:true,manager_version:S.c.published_manager_version}:{}),
    ...(approval?{price_approval:approval.price_approval}:{}),...(checkStockNow?{check_stock:true}:{}),
    ...(S.rental?{rental_session:S.rental.session_id,rental_version:S.rental.version}:track?{rental_session:'new'}:{}),
    history:record?[]:S.history.slice(-3).map(({user,assistant})=>({user,assistant}))};
  try{
    await studioTask('Менеджер готовит ответ…',async()=>{
      const answer=await api(campaign('/dialogue'),'POST',data,false,
        AbortSignal.any([turn.controller.signal,AbortSignal.timeout(60000)]));
      if(turn.discard)return;
      if(answer.request_id!==request_id||answer.config_version!==data.config_version||!answer.text?.trim())
        throw Error('Ответ не соответствует текущему запросу и версии публикации.');
      if(data.rehearsal)await checkScenario(answer,data);
      else if(answer.scenario)throw Error('Выберите режим репетиции сценария.');
      if(turn.discard)return;
      if(approval&&(!currentPriceGrant()||approval!==priceGrant))throw Error('Разрешение на цены истекло. Проверьте прайс заново.');
      if(list(answer.references).length){
        if(answer.references[0].kind==='stock')checkStock(answer.references,checkStockNow&&answer.kind==='read');
        else checkPrices(answer.references,approval);
      }
      if(approval&&answer.kind==='cancelled')await revokePrices(false);
      if(data.rental_session){
        if(answer.kind==='cancelled')updateRental(null);
        else if(data.rental_session==='new'&&!answer.rental&&!answer.references?.length)updateRental(null);
        else acceptRental(answer.rental,data.text,answer);
      }
      S.history=[...S.history,{...answer,user:data.text,assistant:answer.text}].slice(-3);
      $('#conversation').innerHTML=conversation();
      $('#dialogue-form').reset();
      $('#recognized').replaceChildren();releasePreview();$('#preview-audio').replaceChildren();
    });
  }catch(error){if(approval)await revokePrices(false);if(!turn.discard)throw error;}
  finally{
    currentTurn=null;
    cancel.hidden=true;
    $('#dialogue-form textarea').focus();
  }
}
async function cancelTurn(){
  const turn=currentTurn;
  if(!turn||turn.discard)return;
  turn.discard=true;
  $('[data-act=cancel-dialogue]').disabled=true;
  try {
    const reply=await api(campaign('/dialogue/cancel'),'POST',{request_id:turn.request_id},false,AbortSignal.timeout(5000));
    if(reply.request_id!==turn.request_id)throw Error('Отмена не подтверждена сервером.');
    flash(reply.cancelled?'Ответ отменён':'Запрос завершился. Ответ удалён.');
  }catch{report(Error('Ответ скрыт. Сервер не подтвердил отмену вычисления.'));}
  finally{turn.controller.abort();updateRental(null);await revokePrices(false);}
}
function flash(text){
  const n=$('#toast');n.hidden=false;n.textContent=text; clearTimeout(timer);
  timer=setTimeout(()=>{n.hidden=true;},3900);
}
function report(err) {
  const where=modal.open?$('#dialog-error'):($('#ed-detail[open] #ed-error')||notice);
  where.hidden=false;
  where.textContent=[err.path,err.message||'Не удалось выполнить действие'].filter(Boolean).join(' · ');
  const path=String(err.path || '').replace(/\[(\d+)\]/g,'.$1');
  const el=path && [...document.querySelectorAll('[data-bind]')].find(x=>x.dataset.bind.endsWith('.'+path));
  if(el&&!modal.open){el.setAttribute('aria-invalid','true');el.focus();}
  else where.scrollIntoView({block:'nearest'});
  if(!S.tree)root.innerHTML=empty('Нет связи с приложением','Проверьте доступ к серверу и повторите загрузку.',button('refresh','Повторить','refresh'));
}
async function task(fn) {
  if(busy)return;
  busy=true;wipeErrors();document.body.setAttribute('aria-busy','true');
  try{await fn();}catch(err){report(err);}finally{busy=false;document.body.removeAttribute('aria-busy');}
}
// Firefox sends Origin: null for same-origin POSTs under the document's
// no-referrer policy. Send just the origin (never the campaign path or query)
// to our own API. External navigation keeps the document's privacy policy.
const studioRequest = Object.freeze({mode:'same-origin',referrerPolicy:'strict-origin',redirect:'error'});
async function api(path,method='GET',body,blob=false,signal) {
  const headers={Accept:blob?'*/*':'application/json'};
  if(method!=='GET') {
    if(!S.tree?.csrf)throw Error('Не получен ключ сессии. Обновите страницу.');
    headers['X-CSRF-Token']=S.tree.csrf;headers['Content-Type']='application/json';
    if(/\/(?:dialogue(?:\/cancel)?|prices\/(?:preview|confirm|revoke|voice)|stock\/voice)$/.test(path))
      headers['X-Studio-Session']=studioSession;
  }
  let response;
  try {response=await fetch('/api'+path,{method,headers,signal,credentials:'same-origin',...studioRequest,
      cache:'no-store',body:body===undefined?undefined:JSON.stringify(body)});}
  catch{if(signal?.aborted)throw Error('Превышено время ожидания. Сервер не подтвердил завершение операции.');
    if(body?.command_id&&/^\/managers(?:\/[^/]+\/campaigns)?$/.test(path))
      throw Error('Нет подтверждения от сервера. Повторите создание в этой же форме, чтобы не создавать копию.');
    throw Error(method==='GET'?'Сервер недоступен. Повторите загрузку.':'Сервер не подтвердил операцию. Обновите данные перед повтором.');}
  if(!response.ok){
    let detail;
    try{detail=(await response.json()).detail;}catch{detail=null;}
    const err=Error(detail?.message || (typeof detail==='string'?detail:'Ошибка запроса')+
      ' ('+response.status+')');
    err.path=detail?.path;
    if(response.status===409)err.message+=' Обновите данные, чтобы увидеть актуальную версию.';
    throw err;
  }
  return blob?response.blob():response.status===204?null:response.json();
}
function uuid(){
  if(crypto.randomUUID)return crypto.randomUUID();
  const b=crypto.getRandomValues(new Uint8Array(16));
  b[6]=b[6]&15|64;b[8]=b[8]&63|128;
  return Array.from(b,(v,i)=>[4,6,8,10].includes(i)?'-'+v.toString(16).padStart(2,'0'):v.toString(16).padStart(2,'0')).join('');
}
function dialog(title,content,submit,handler,css=''){
  pauseDialogAudio();modal.className=css;
  modal.innerHTML=`<form id="modal-form"><div class="modalhead between"><h2 id="dialog-title">${esc(title)}</h2>
      ${ib('close','Закрыть','x')}</div>
    <div class="body"><div id="dialog-error" role="alert"></div>${content}
    <footer class="modalfoot">${button('close',submit?'Отмена':'Закрыть')}${submit?`<button class="btn main primary" type="submit">${esc(submit)}</button>`:''}</footer></div></form>`;
  if(!modal.open)modal.showModal();
  modal.scrollTop=0;
  $('#modal-form').onsubmit=event=>{
    event.preventDefault();
    task(async()=>{
      const form=event.currentTarget;
      if(!handler)return;
      const result=await handler(new FormData(form),form);
      if(result!==false && form=== $('#modal-form'))modal.close();
    });
  };
}
function markDirty(kind) {
  S.dirty=kind;editorTrackDirty();
  const flag=$('#dirty');
  if(flag)flag.hidden=false;
}
const canLeave=()=>!S.dirty||confirm('Сбросить несохранённые изменения?');
const formButtons=()=>`<div class="actions"><span id="dirty" class="dirty" ${S.dirty?'':'hidden'}>Не сохранено</span>
  ${button('save','Сохранить','save','','secondary')}${S.c&&S.tab!=='profile'?button('publish','Опубликовать','check','','primary'):''}</div>`;
function renderTree() {
  const sidebar=$('#sidebar'), managers=S.tree.managers;
  sidebar.innerHTML=`<div class="row"><h2>Менеджеры</h2>${ib("ux-tree-close","Закрыть","x")}${button('new-manager','','plus','','icon','aria-label="Добавить менеджера" title="Добавить менеджера"')}</div>
    ${managers.length?`<div class="roster">${managers.map(m=>`<section>
      ${button('manager',m.name,'team',m.id,'branch '+(S.manager?.id===m.id?'open':''))}
      ${m.usage?`<div class="usage">Занято ${esc(m.usage.used)} из ${esc(m.usage.limit??'∞')} · ${esc(word(m.usage.decision))}</div>`:''}
      <div class="children">${m.campaigns.map(c=>button('campaign',c.name,'',c.id,'leaf '+(c.id===S.c?.id?'chosen':''))).join('')}
        ${button('new-campaign','Новая кампания','plus',m.id,'flat small')}</div></section>`).join('')}</div>${button('templates','Шаблоны','file','','small flat template-link')}`:
    '<p class="hint">Здесь появятся менеджеры и их кампании.</p>'}`;
}
function render(){
  $('#toast').hidden=true;
  releasePreview();
  if(priceGrant&&!currentPriceGrant())void revokePrices(false);
  if(S.page!==0||S.tab!=='simulate'){S.history=[];S.rental=null;S.rehearsal=false;}
  if(S.page!==3||S.tab!=='training'){S.session=null;S.trainings=[];}
  const p=pages[S.page];
  document.title=(S.c?.name||p[1])+' · Agrobot';
  const url=new URL(location.href);
  url.searchParams.set('screen',String(S.page+1));
  for (const [k,v] of [['campaign',S.c?.id],['manager',S.manager?.id]]) {
    if(v)url.searchParams.set(k,v);else url.searchParams.delete(k);
  }
  if(S.page===1&&S.tab==='contacts')url.searchParams.set('tab','contacts');
  else url.searchParams.delete('tab');
  history.replaceState(null,'',url);
  browserPhoneView?.detach();browserPhoneView=null;
  cancelOverview();renderHeader();
    renderTree();
  if(!S.tree.managers.length) {
    root.innerHTML=`<section class="welcome"><div><div class="kicker">Голосовые кампании</div><h1>Создайте первого<br>ИИ-менеджера</h1>
      <p>Настройте голос, добавьте сценарий и подготовьте базу контактов для первой кампании.</p>
      <div class="actions">${browserPhoneLink()}${button('new-manager','Создать менеджера','plus','','primary large')}${button('templates','Шаблоны','file','','flat')}</div></div>
      <div class="ux-voice">${wave()}</div></section>
      <section class="guide">${[['team','Определите роль','Выберите отрасль и представление менеджера.'],['file','Составьте сценарий','Задайте вопросы, поля карточки и правила.'],['phone','Подготовьте очередь','Проверьте контакты и расписание перед запуском.']].map(([g,title,t])=>`<div>${icon(g)}<h3>${title}</h3><p>${t}</p></div>`).join('')}</section>`;
    return;
  }
if(!S.c){
    const profile=S.page===0;
    root.innerHTML=`${head(esc(S.manager.name),profile?formButtons():button('tree','Выбрать кампанию','team'),'Профиль ИИ-менеджера')}<div class="legacy">${profile?configuration():empty('Выберите кампанию','Откройте её в списке менеджеров или создайте новую.',button('new-campaign','Создать кампанию','plus',S.manager.id,'primary'))}</div>`;
    if(S.tree.studio?.browser_phone)root.insertAdjacentHTML('afterbegin','<div class="bp-links">'+browserPhoneLink()+'</div>');
    if(profile)window.managerAssistant?.mount();
    return;
  }
  root.innerHTML=[editorPage,queuePage,resultsUI,journalUI][S.page]();
  if(S.tree.studio?.browser_phone)root.insertAdjacentHTML('afterbegin','<div class="bp-links">'+browserPhoneLink()+'</div>');
  if(S.tree.studio?.public_demo)root.insertAdjacentHTML('afterbegin',
    '<p class="sm muted" role="note">Открытая тестовая студия · Используйте только вымышленные номера и данные. Звонки поступают в браузер.</p>');
  if(S.page===0)editorAfterRender();
  if(S.page===1)queueAfterRender();
  if(S.page===2&&S.mode==='home')void loadOverview();

}

// Browser test calls are independent of queue runs. Restoring a page issues GETs only.
let browserPhoneView=null;
function browserPhoneLink(){
  return S.tree.studio?.browser_phone
    ?`<a class="btn bp-link" href="/phone-test/" target="_blank" rel="noopener noreferrer" title="Открыть трубку в новой вкладке">${ic('phone')}Телефон-тест</a>`:'';
}
function browserPhonePanel(){
  if(!S.tree.studio?.browser_phone)return '';
  return `<section id="bp-panel" class="box bp-panel" aria-label="Звонки в браузер">
    <div class="row"><div><strong>Браузерные звонки</strong><p id="bp-info" class="muted sm" role="status"></p></div>
      <div class="actions">${button('browser-refresh','Обновить','refresh','','small flat')}
        ${button('q-browser-call','Позвонить в браузер','phone','','','disabled aria-haspopup="dialog"')}</div></div>
    <div id="bp-calls" aria-live="polite"></div></section>`;
}
function attachBrowserPhone(){
  const panel=$('#bp-panel');
  if(!panel)return;
  const c=S.c,path=campaign('/browser-phone'),info=$('#bp-info'),calls=$('#bp-calls');
  const start=panel.querySelector('[data-act=q-browser-call]');
  const mounted=()=>panel.isConnected&&S.c===c;
  let state,reader,timer,sending=false,lastRows='',error='';
  const labels={ready:'Готов',offline:'Не в сети',busy:'Занят',blocked:'Запрет звонка',
    ringing:'Идёт вызов',connected:'Разговор',completed:'Завершён',rejected:'Отклонён',
    timeout:'Нет ответа',failed:'Ошибка',cancelled:'Отменён',disconnected:'Связь прервана'};
  const active=data=>list(data?.calls).filter(v=>v.active);
  const waiting=data=>list(data?.calls).some(v=>v.active||(v.dual_pending&&!v.dual_report));
  function selection(){
    if(!mounted())return;
    const count=qSelected().length;
    const ready=list(state?.contacts).filter(v=>v.status==='ready'&&S.checked.has(v.contact_id)).length;
    start.disabled=sending||!c.published_version||!count;
    const note=sending?'Ждём подтверждения…':error||state?.reason||(!c.published_version?'Сначала опубликуйте кампанию.':
      !count?'Выберите контакты и подключите их номера в «Телефоне-тесте».':
      state?`Готовы ${ready} из ${count} выбранных. Перед звонком проверим ещё раз.`:'Проверяем подключение трубок…');
    if(info.textContent!==note)info.textContent=note;
  }
  function show(data){
    if(!mounted())return;
    if(!Array.isArray(data?.calls)||!Array.isArray(data.contacts)||!Number.isInteger(data.limit))
      throw Error('Сервер не подтвердил состояние трубок.');
    state=data;error='';selection();
    const rows=[...active(data),...data.calls.filter(v=>!v.active).slice(0,3)].map(v=>
      `<div class="row bp-call"><span class="time">${esc(v.phone)}</span>
        <span class="sm ${v.active?'bp-live':'muted'}">${esc(labels[v.status]||'Нет данных')}${v.turns>0?' · Реплик — '+esc(v.turns):''}</span>
        ${v.dual_report?button('browser-report','Учебный отчёт','',v.call_id,'small'):
          v.dual_pending?'<span class="sm muted">Проверяем карточку…</span>':''}
        ${v.active?button('browser-stop','Завершить','',v.call_id,'danger small',`aria-label="Завершить звонок ${esc(v.phone)}"`):''}</div>`).join('');
    if(lastRows!==rows){calls.innerHTML=rows;lastRows=rows;}
    if(waiting(data))timer=setTimeout(()=>void refresh(),1800);
  }
  function detach(){
    clearTimeout(timer);
    reader?.abort();reader=null;
  }
  async function refresh(){
    if(!mounted()||sending)return;
    detach();
    const ctrl=reader=new AbortController(),deadline=setTimeout(()=>ctrl.abort(),12000);
    try{
      const data=await api(path,'GET',undefined,false,ctrl.signal);
      if(reader!==ctrl||!mounted())return;
      show(data);
      return data;
    }catch(err){
      if(reader!==ctrl||!mounted())return;
      error='Состояние звонков неизвестно. '+err.message;
      selection();
      if(waiting(state))timer=setTimeout(()=>void refresh(),3500);
    }finally{
      clearTimeout(deadline);
      if(reader===ctrl)reader=null;
    }
  }
  async function send(suffix,body){
    if(!mounted()||sending)return;
    detach();sending=true;selection();
    const ctrl=new AbortController(),deadline=setTimeout(()=>ctrl.abort(),25000);
    try{
      const data=await api(path+suffix,'POST',body,false,ctrl.signal);
      sending=false;
      show(data);
    }catch(err){
      // A missed response is not a reason to redial. Reconcile with GET only.
      sending=false;
      await refresh();
      throw err;
    }finally{clearTimeout(deadline);}
  }
  async function confirmCall(previous){
    const values=previous?new FormData(previous):null;
    if(previous)previous.querySelector('[type=submit]').disabled=true;
    const data=await refresh();
    if(!mounted()||(previous&&(!modal.open||!previous.isConnected)))return;
    if(!data)throw Error(error||'Не удалось проверить подключение трубок.');
    const selected=qSelected();
    if(!selected.length)throw Error('Выберите контакты для звонка.');
    if(!c.published_version||data.config_version!==c.published_version||
      data.manager_version!==c.published_manager_version)
      throw Error('Публикация изменилась. Обновите кампанию перед звонком.');
    const byId=new Map(data.contacts.map(v=>[v.contact_id,v]));
    const targets=selected.map(v=>byId.get(v.contact_id)||{...v,status:'offline'});
    const ids=targets.filter(v=>v.status==='ready').map(v=>v.contact_id);
    const limit=Math.min(3,data.limit),slots=Math.max(0,limit-active(data).length);
    const reason=data.reason||(!ids.length?'Откройте «Телефон-тест» и подключите выбранные номера.':
      !slots?'Все линии заняты. Дождитесь окончания разговора.':
      ids.length>slots?`Свободных линий — ${slots}. Уменьшите выбор в списке контактов.`:'');
    const sources=list(data.sources);
    const source=c.published_source_id?sources.find(v=>v.id===c.published_source_id):
      sources.length===1&&sources[0].id?sources[0]:null;
    const manager=S.tree.managers.find(m=>m.id===c.published_manager_id)||S.manager;
    const command_id=uuid();
    dialog('Звонок в браузер',`<div class="bp-confirm">
      <p>Ручной тест без оператора и без запуска очереди. Звонок поступит только на готовые трубки в браузере. Недоступные номера пропустим, повторного набора не будет.</p>
      <dl>${pair('Кампания',esc(c.name))}${pair('Публикация',esc(data.config_version))}
        ${pair('Менеджер',esc(manager.name)+' · версия '+esc(data.manager_version))}</dl>
      <div class="row"><strong>Готовы ${ids.length} из ${selected.length}</strong>
        ${button('browser-refresh','Обновить','refresh','','small flat')}</div>
      <div class="bp-targets">${targets.map((v,i)=>`<div class="row bp-call">
        <span>${esc(selected[i].enterprise)} <span class="time">${esc(v.phone)}</span></span>
        <span class="${v.status==='ready'?'bp-live':'muted'}">${esc(labels[v.status]||'Недоступен')}</span></div>`).join('')}</div>
      ${reason?`<p class="note">${esc(reason)}</p>`:`<p class="muted sm">Нажимая «Позвонить в браузер», вы подтверждаете звонок по опубликованной версии кампании. Одновременно доступно до ${limit} линий.</p>`}
      ${window.dualSettings?.examples(c,values?.get('dual_example')||'')||''}
      ${source?`<label class="check"><input type="checkbox" name="price" value="${esc(source.id)}" ${values?.get('price')===String(source.id)?'checked':''}>Разрешаю назвать цены из прайса «${esc(source.name||source.id)}»</label>`:''}
      ${data.stock?`<label class="check"><input type="checkbox" name="stock" ${values?.has('stock')?'checked':''}>Разрешаю проверить наличие на учебном складе без бронирования</label>`:''}
    </div>`,'Позвонить в браузер',async(form,element)=>{
      const current=qSelected();
      if(reason||!mounted()||c.published_version!==data.config_version||c.published_manager_version!==data.manager_version||
        current.length!==selected.length||selected.some((v,i)=>v.contact_id!==current[i].contact_id))
        throw Error('Проверьте публикацию и выбранные контакты заново.');
      const example=form.get('dual_example');
      if(example&&(form.has('price')||form.has('stock')))throw Error('Для учебного примера отключите прайс и склад.');
      element.querySelector('[type=submit]').disabled=true;
      modal.close();
      await send('',{command_id,confirm:true,config_version:data.config_version,
        ...(example?{dual_example:example}:{}),
        manager_version:data.manager_version,contact_ids:ids,
        ...(source&&form.has('price')?{source_id:source.id}:{}),
        ...(data.stock&&form.has('stock')?{check_stock:true}:{})});
    });
    modal.querySelector('[type=submit]').disabled=!!reason;
    window.dualSettings?.bindExample(modal.querySelector('form'));
  }
  browserPhoneView={detach,selection,refresh,confirmCall,report(id){
    const row=list(state?.calls).find(v=>v.call_id===id);
    if(!row?.dual_report)throw Error('Учебный отчёт ещё не готов.');
    window.dualSettings?.training(row.dual_report);
  },stop(id){
    if(id&&active(state).some(v=>v.call_id===id))return send('/stop',{call_id:id});
    return refresh();
  }};
  selection();
  if(c.published_version)void refresh();
}

window.addEventListener('pageshow',event=>{
  if(event.persisted)void browserPhoneView?.refresh();
});
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden&&!modal.open&&!busy)void browserPhoneView?.refresh();
});


const edits=[['dialogue','Сценарий'],['schema','Поля карточки'],['knowledge','База знаний'],
  ['funnel','Правила'],['tools','Инструменты'],['simulate','Проверка']];
const scalar=[['string','Текст'],['number','Число'],['boolean','Да или нет'],['enum','Список'],['datetime','Дата и время']];
const fieldTypes=[...scalar,['array<object>','Таблица позиций']];
const actions=['complete','retry','manager_review','callback_evening','schedule_date'].map(x=>[x,word(x)]);
const opNames={eq:'Равно',is_null:'Не заполнено',any_null:'Пусто хотя бы в одной строке',empty_array:'Нет позиций'};
function pairsView(path,title,left,right) {
  const values=S.pairs[path]??=[];
  return panel(title,values.map(([k,v],i)=>`<div class="pair">
    ${input(left,'key',k,'text',`data-pair="${esc(path)}" data-index="${i}" data-column="0"`)}
    ${box(right,`<textarea rows="2" data-pair="${esc(path)}" data-index="${i}" data-column="1">${esc(v)}</textarea>`)}
    ${remove('remove-pair',path+':'+i)}</div>`).join('') || '<p class="muted">Нет записей</p>',
    '',button('add-pair','Добавить','plus',path,'small'));
}
function initPairs() {
  S.pairs={};
  if(!S.c)return;
  for(const key of ['branches','objections'])S.pairs['c.blocks.dialogue.'+key]=Object.entries(S.c.blocks.dialogue[key]||{});
  S.c.blocks.actions.tools.forEach((t,i)=>{
    if(!('id' in t))return;
    for(const key of pairKeys(t))S.pairs[`c.blocks.actions.tools.${i}.${key}`]=Object.entries(get(`c.blocks.actions.tools.${i}.${key}`)||{});
  });
}
function applyPairs(){
  for(const [path,entries] of Object.entries(S.pairs)) {
    const rows=entries.map(([key,v])=>[key.trim(),v.trim()]);
    if(rows.some(r=>!r[0]||!r[1])||new Set(rows.map(r=>r[0])).size!==rows.length)
      throw Error('Заполните обе колонки и уберите повторяющиеся ключи в разделе «'+({branches:'Ветки разговора',objections:'Возражения',params:'Параметры',result_paths:'Пути ответа'})[path.split('.').at(-1)]+'».');
    set(path,Object.fromEntries(rows));
  }
}
function checks(path,values){
  return `<div class="checks">${values.map(v=>`<label class="check"><input type="checkbox" data-array="${esc(path)}" value="${esc(v)}" ${get(path).includes(v)?'checked':''}> ${esc(path==='p.skills'?word(v):v)}</label>`).join('')||'Нет доступных значений'}</div>`;
}
function configuration(){
  if(!S.c) return `<div class="callout row"><div><strong>Кампании менеджера</strong>
    <p>${S.manager.campaigns.length?`Создано кампаний: ${S.manager.campaigns.length}`:'Создайте кампанию, чтобы настроить диалог и импортировать контакты.'}</p></div>
    ${button('new-campaign','Создать кампанию','plus',S.manager.id,'primary')}</div>`+
    panel('Представление',grid(field('p.identity.name','Имя')+field('p.identity.organization','Организация')+
      field('p.identity.position','Должность')+field('p.role','Роль')+field('p.instructions','Базовые инструкции','area',[],'','wide')),
      'Общие настройки действуют во всех кампаниях этого менеджера после публикации.')+
    '<div id="manager-assistant"></div>'+
    panel('Голос и речь',grid(voiceField()+field('p.language','Язык')+field('p.style','Стиль')+
      field('p.pace','Темп')+field('p.pronunciation','Произношение','area',[],'','wide'))+profileVoice())+
    panel('Общие знания и права',field('p.knowledge_base','База знаний','area')+'<h3>Навыки</h3>'+checks('p.skills',S.tree.skills)+
      '<h3>Разрешённые номера</h3>'+checks('p.dids',S.tree.dids)+grid(field('p.default_did','Исходящий номер','select',S.p.dids)+
      field('p.timezone','Часовой пояс')+field('p.limit','Параллельных звонков','number',[],'min="1" step="1"'),'three'));
  const d='c.blocks.dialogue.';
  const views={
    dialogue:()=> panel('Задача кампании',grid(field('c.name','Название кампании')+field(d+'role','Роль менеджера')+
      field(d+'goal','Цель разговора','area',[],'','wide')+field(d+'script','Сценарий разговора','area',[],'','wide')+
      field(d+'knowledge_base','Справка для этой кампании','area',[],'','wide')+
      field(d+'collect','Вести диалог по полям карточки','check',[],S.c.template==='blank'?'disabled':'')+
      '<p class="hint">В этом режиме менеджер задаёт вопросы по порядку полей. Проверка справочников доступна по разрешённым инструментам чтения.</p>'+
      (S.c.template==='agro'?field(d+'source_id','Название источника цен в базе знаний','text',[],'required')+
        '<p class="hint">Укажите точное название коммерческого CSV. После сохранения базы и публикации кампании откройте «Проверка» и подтвердите прайс.</p>':'')),
      `Профиль ${S.manager.name} · версия ${S.c.manager_version} · голос ${S.p.voice}`,
      '<div class="profile-group">'+button('manager','Открыть профиль','team',S.manager.id,'flat small')+
        button('reassign','Сменить менеджера','','','small')+'</div>')+
      ((list(S.c.previous_versions).length||S.c.template==='agro')?panel('Версии и перенос',
        '<div class="actions">'+list(S.c.previous_versions).map(v=>button('restore-draft','Версия '+v,'',v,'small')).join('')+
        (S.c.template==='agro'?button('restore-draft','Обновить старую схему Агро','','agro-migration','small'):'')+'</div>',
        'Создаётся черновик с прежними настройками кампании и её справочниками. Профиль, права и текущие разговоры сохраняются. Для применения потребуется публикация.'):'')+
      pairsView(d+'branches','Ветки разговора','Условие','Что сказать')+pairsView(d+'objections','Возражения','Возражение','Ответ'),
    schema:()=>panel('Структура карточки',schemaFields('c.blocks.schema.fields'),
      'Каждому полю можно задать независимые требования. Ключ связывает поле с правилами. Для нескольких позиций выберите «Таблица позиций».',
      button('add-field','Добавить поле','plus','c.blocks.schema.fields','small')),
    funnel:rulesView, knowledge:knowledgeView, tools:toolsView, simulate:simulateView
  };
  return tabs(edits,S.tab,'tab') + views[S.tab]();
}
function speechFields(p,f) {
  const spoken=f.confirmation?f.confirmation==='spoken':['number','datetime'].includes(f.type);
  return `<details class="speech-settings"><summary>Вопрос и устная сверка</summary>${grid(
    field(p+'.question','Вопрос менеджера','text',[],'placeholder="По умолчанию используется подпись поля"','wide')+
    field(p+'.confirmation','Сверка ответа','select',[['','По типу поля'],['spoken','Повторить и дождаться ответа'],['none','Без повтора']])+
    (f.type==='number'?field(p+'.unit_aliases','Варианты единицы через запятую','list'):'')+
    (f.type==='string'?field(p+'.branch_values','Допустимые значения для ветвления','list'):'')+
    (spoken?field(p+'.readback','Текст сверки','text',[],'placeholder="{label} {value} {unit}, верно?"','wide'):'')
  )}<p class="hint">В тексте сверки используйте {value}, {label}, {unit} и ключи полей той же строки в фигурных скобках. Для числа с единицей собеседник должен произнести её.</p></details>`;
}
function schemaFields(path,child=false) {
  return get(path).map((f,i)=>{
    const p=`${path}.${i}`, table=f.type==='array<object>';
    return `<article class="entry"><div class="row"><strong class="ordinal">${child?'Колонка':'Поле'} ${i+1}</strong>
      ${remove('delete-field',p)}</div>${grid(field(p+'.label','Подпись')+field(p+'.key','Ключ')+
      field(p+'.type','Тип','select',child?scalar:fieldTypes)+(table?'':field(p+'.unit','Единица измерения')))} 
      ${f.type==='enum'?field(p+'.options','Варианты через запятую','list'):''}${table?'':speechFields(p,f)}
      <div class="checks">${field(p+'.required_before_call','До звонка','check')+
      field(p+'.ask_in_call','Выяснить в разговоре','check')+field(p+'.required_for_completion','Для полного результата','check')}</div>
      ${table?`<div class="nested">${schemaFields(p+'.fields',true)}${button('add-field','Добавить колонку','plus',p+'.fields','small')}</div>`:''}</article>`;
  }).join('')||'<p class="muted">Полей пока нет</p>';
}
function allFields(){
  return S.c.blocks.schema.fields.flatMap(f=>[[f.key,f],...list(f.fields).map(c=>[f.key+'.'+c.key,c])]);
}
function ops(key){
  const field=allFields().find(x=>x[0]===key)?.[1];
  return key.includes('.')?['any_null']:field?.type==='array<object>'?['empty_array']:['eq','is_null'];
}
function conditionValue(p,rule){
  const f=allFields().find(x=>x[0]===rule.when.field)?.[1];
  if(rule.when.op!=='eq')return '';
  const choices=f?.type==='boolean'?[['true','Да'],['false','Нет']]:f?.options;
  return field(p+'.when.value','Значение',choices?'select':f?.type==='number'?'number':'text',
    choices||[],f?.type==='number'?'step="any"':f?.type==='datetime'?'placeholder="Дата и время с зоной"':'');
}
function rulesView(){
  const p='c.blocks.funnel.',f=S.c.blocks.funnel;
  const section=(key,title,target)=>panel(title,list(f[key]).map((rule,i)=>{
    const base=p+key+'.'+i;
    return `<article class="entry"><div class="row">${field(base+'.rule_id','Код правила')}${remove('remove',base)}</div>
      ${grid(field(base+'.when.field','Поле','select',allFields().map(([k,v])=>[k,(v.label||k)+' · '+k]))+
      field(base+'.when.op','Условие','select',ops(rule.when.field).map(k=>[k,opNames[k]]))+conditionValue(base,rule)+
      field(base+'.'+target,target==='stage'?'Перейти на этап':'Следующее действие','select',target==='stage'?f.stages:actions))}
      </article>`;
  }).join('')||'<p class="muted">Условия не заданы</p>','',button('add-rule','Добавить правило','plus',key,'small'));
  const routes=f.refusal_routes||{};
  return panel('Этапы воронки',f.stages.map((name,i)=>`<div class="row compact">
      ${field(p+'stages.'+i,`Этап ${i+1}`)}<div class="actions">
      ${i?button('move-stage','Выше','',i,'small'):''}${remove('remove',p+'stages.'+i)}</div></div>`).join(''),
      'Правила применяются в указанном порядке.',add('add-stage','Добавить этап'))+
    section('rules','Переходы между этапами','stage')+section('triggers','Отложенные действия','next_action')+
    panel('Маршруты отказа',grid(Object.entries(routes).map(([k,r])=>
      `<div><h3>${esc(word(k))}</h3><p>${esc(r.scope==='owner'?'Запрет для всего владельца':'Только для этой кампании')}</p>`+
      field(p+'refusal_routes.'+k+'.rule_id','Правило')+(k==='non_target'?field(p+'refusal_routes.non_target.stage','Этап','select',f.stages):'')+'</div>').join(''))+
      field(p+'busy_rule_id','Правило при занятости','select',[['','Сохранить текущий этап'],...list(f.rules).filter(r=>r.when.op==='eq').map(r=>r.rule_id)])+
      field(p+'positions_field','Таблица позиций','select',[['','Не выбрана'],...S.c.blocks.schema.fields.filter(x=>x.type==='array<object>').map(x=>x.key)])+
      (!Object.keys(routes).length?'<p>Маршруты не заданы.</p>':''));
}
function pairKeys(t){
  return [...(t.kind==='knowledge'?[]:['params','result_paths']),...(t.lookup?['lookup.match','lookup.speak','lookup.types']:[])];
}
function lookupView(t,p,i) {
  if(t.mode!=='read')return '';
  if(!t.lookup)return button('lookup-on','Настроить поиск по полям','plus',i,'small');
  const scope=p+'.lookup.';
  return panel('Поиск по составному ключу',
    (t.kind==='knowledge'?field(scope+'source_id','Название коммерческого CSV в базе знаний'):button('lookup-off','Отключить сопоставление','',i,'flat small'))+
    field(scope+'table','Таблица входных данных','select',[['','Поля карточки'],...S.c.blocks.schema.fields.filter(f=>f.type==='array<object>').map(f=>[f.key,f.label||f.key])])+
    (t.lookup.table?field(scope+'columns','Ключи входов из каждой строки через запятую','list'):'')+
    pairsView(scope+'match','Как найти строку','Ключ входного поля','Колонка в источнике')+
    pairsView(scope+'speak','Что разрешено произнести','Колонка в источнике','Подпись и единица')+
    pairsView(scope+'types','Типы озвучиваемых значений','Колонка в источнике','string, number, boolean или datetime')+
    field(scope+'option_id','Колонка с ID варианта (для нескольких результатов)')+
    (t.lookup.time?grid(field(scope+'time.date','Ключ даты')+field(scope+'time.timezone','Ключ часового пояса')+
     field(scope+'time.start','Колонка начала интервала'))+button('time-off','Убрать расписание','',i,'flat small'):
     button('time-on','Проверять дату и часовой пояс','plus',i,'small')),
    'Используются все указанные ключи. Для одиночного результата неоднозначная выдача требует уточнения.');
}
function toolsView(){
  return stockPanel()+panel('Интеграции',S.c.blocks.actions.tools.map((t,i)=>{
    const p='c.blocks.actions.tools.'+i, write=t.mode==='write';
    if(t.kind==='knowledge')return `<article class="entry"><div class="row"><h3>Чтение справочника</h3>${remove('delete-tool',i)}</div>`+
      grid(field(p+'.id','Код инструмента')+field(p+'.skill','Навык менеджера','select',S.p.skills.map(k=>[k,word(k)]))+
        field(p+'.inputs','Входные ключи через запятую','list')+field(p+'.label','Название для диалога','text',[],'maxlength="128"'))+field(p+'.description','Когда и для чего вызывать','area',[],'maxlength="1000"')+lookupView(t,p,i)+'</article>';
    if(stockMode()&&S.c.stock_catalog_id&&t.id==='stock_read')return '<article class="entry"><h3>Проверка наличия</h3><p>Локальный каталог · REST · только чтение. Перед озвучиванием менеджер повторно сверяет остаток.</p></article>';
    if(!('id' in t))return `<article class="entry"><div class="row"><div><h3>Навык · ${esc(word(t.skill))}</h3>
      <p>Доступ разрешён в профиле. Адрес REST API не настроен.</p></div>${remove('delete-tool',i)}</div></article>`;
    return `<article class="entry"><div class="row"><h3>${esc(t.id||'Новый инструмент')}</h3>${remove('delete-tool',i)}</div>`+
      field(p+'.description','Когда и для чего вызывать','area',[],'maxlength="1000"')+grid(field(p+'.id','Код инструмента')+field(p+'.label','Название для диалога','text',[],'maxlength="128"')+field(p+'.skill','Навык менеджера','select',S.p.skills.map(k=>[k,word(k)]))+
      field(p+'.kind','Протокол','select',[['rest','REST API'],['webhook','Webhook']])+
      field(p+'.mode','Действие','select',[['read','Чтение'],['write','Запись']])+
      field(p+'.method','Метод','select',write?['POST','PUT','PATCH','DELETE']:['GET','HEAD','POST'])+
      field(p+'.url','Адрес','url',[],'placeholder="https://"')+
      field(p+'.secret_ref','Имя секрета в хранилище')+field(p+'.inputs','Входные ключи через запятую','list')+
      field(p+'.success_status','Статус успеха')+
      field(p+'.retry_policy','Повтор','select',[['none','Без повтора'],write?['same_key','Тот же ключ']:['bounded','Ограниченный']])+
      field(p+'.conflict_policy','Конфликт','select',[['stop','Остановить'],['reconfirm','Запросить согласие повторно']])+
      (write?field(p+'.idempotency_header','Заголовок ключа повтора'):'')+
      field(p+'.consent_required','Требуется согласие','check',[],write?'disabled':''))+
      pairsView(p+'.params','Параметры запроса','Параметр','Ключ входных данных')+
      pairsView(p+'.result_paths','Пути ответа','Поле','Путь через точку')+
      lookupView(t,p,i)+(t.verification?`<details><summary>Сверка записей</summary>${details(t.verification)}</details>`:'')+'</article>';
  }).join('')||empty('Нет подключённых инструментов','Добавьте REST API или Webhook.'),
  'Вводите только ссылку на секрет. Проверка настроек не отправляет запросов.',add('add-tool','Добавить инструмент')+button('add-knowledge-tool','Подключить CSV','plus','','small'));
}
function knowledgeView() {
  return panel('Документы кампании',S.docs.map((doc,i)=>{
    const p='docs.'+i;
    return `<article class="entry"><div class="row"><h3>Документ ${i+1}</h3>${remove('remove',p)}</div>
      ${grid(field(p+'.id','Название источника')+
        field(p+'.format','Формат','select',[['md','Markdown'],['txt','Текст'],['csv','CSV'],['json','JSON']]))}
      ${field(p+'.content','Содержимое','area')}${field(p+'.commercial','Коммерческий источник','check')}</article>`;
  }).join('')||empty('Добавьте первый источник','Загрузите файл или внесите текст вручную.'),
  `Версия ${S.c.knowledge_version}. При сохранении список документов обновится целиком. Затем опубликуйте кампанию.`,
  `<div class="actions">${add('add-doc','Добавить')}<label class="filebutton">Загрузить файл<input type="file" id="file-doc" accept=".txt,.md,.csv,.json"></label></div>`)+
    (S.c.template==='agro'?panel('Прайс для голосовой проверки',
      '<p>Загрузите CSV в кодировке UTF-8. Укажите такое же название, как в поле источника цен на вкладке «Сценарий», и отметьте «Коммерческий источник».</p>'+
      '<details><summary>Как подготовить CSV</summary><p>Разделитель — запятая. Названия столбцов и порядок должны совпадать.</p>'+
      '<code class="csv-header">resource,period,price,unit,vat,basis,valid_from,valid_until</code>'+
      '<p>Укажите культуру в именительном падеже, текущий месяц в формате ГГГГ-ММ и цену в целых рублях от 1 до 999999. Единица — ₽/т. Для НДС укажите «с НДС» или «без НДС», для отгрузки — «самовывоз» или «доставка».</p>'+
      '<p>Начало и конец действия укажите в формате ГГГГ-ММ-ДДTчч:мм:сс со смещением часового пояса. Сохраните базу и повторно опубликуйте кампанию.</p></details>'):'')+
    panel('Проверить поиск',`<form id="search-doc" class="inline">${input('Поисковый запрос','query','','search','required')}
      ${select('Источник цен','source',[['','Общий поиск'],...S.docs.filter(x=>x.commercial).map(x=>x.id)])}<button>Найти</button></form>
      <div id="matches"></div>`,'Поиск выполняется по сохранённой базе.');
}
const publishedFields=()=>S.c.published_fields?.length?S.c.published_fields:S.c.blocks.schema.fields;
function simulateView(){
  if(!S.c.published_version)return empty('Сначала опубликуйте кампанию','Чтобы проверить голос, диалог и правила карточки, нажмите «Опубликовать» и подтвердите настройки. Звонков не будет.');
  return (trainingEnabled()?panel('Тренировка с записью','<p>Проверьте синтетический разговор и подтвердите источники чисел в отдельном учебном сеансе.</p>','',button('training-list','Открыть тренировки','wave')):'')+dialoguePanel()+panel('Проверка карточки',`<form id="sample-form">${grid(publishedFields().map((f,i)=>{
    const val=S.example?.[f.key];
    if(f.type==='array<object>')return `<div class="wide entry"><div class="row"><h3>${esc(f.label||f.key)}</h3>
      ${button('sample-add','Добавить позицию','plus',i,'small')}</div>${list(val).map((row,j)=>`<div class="entry">
      <div class="row"><strong>Позиция ${j+1}</strong>${remove('sample-delete',i+':'+j)}</div>
      ${grid(f.fields.map((c,k)=>sampleField(c,row[c.key],i+'-'+j+'-'+k)).join(''))}</div>`).join('')}</div>`;
    return sampleField(f,val,String(i));
  }).join(''))}${input('Неудачных уточнений','failures',0,'number','min="0" step="1" required')}<div class="actions"><button class="primary">Проверить правила</button></div></form><div id="simulation"></div>`,
  'Проверяются опубликованные правила. Пустое значение означает, что ответ неизвестен. Звонок не создаётся.');
}
function sampleField(f,val,name){
  const title=f.label||f.key;
  return ['boolean','enum'].includes(f.type)?select(title,name,[['','Не указано'],...(f.type==='enum'?f.options:[['true','Да'],['false','Нет']])],val):
    input(title,name,val??'',f.type==='number'?'number':'text',f.type==='datetime'?'placeholder="Дата и время с зоной"':'step="any"');
}
function readSample() {
  const form=new FormData($('#sample-form'));
  const value=(f,key)=>{const v=form.get(key);return v===''?null:f.type==='boolean'?v==='true':f.type==='number'?Number(v):v;};
  S.example=Object.fromEntries(publishedFields().map((f,i)=>[f.key,f.type!=='array<object>'?value(f,String(i)):
    list(S.example?.[f.key]).map((row,j)=>Object.fromEntries([['item_id',row.item_id],
      ...f.fields.map((c,k)=>[c.key,value(c,i+'-'+j+'-'+k)])]))]));
  return S.example;
}


const schedule=[['pause_minutes','Общая пауза, мин'],['recheck_minutes','Повторная проверка, мин'],
  ['cross_campaign_minutes','Пауза между кампаниями, мин'],['lateness_minutes','Допуск опоздания, мин'],
  ['protection_minutes','Защита мощности, мин'],['stale_seconds','Проверка активности, с'],['asr_final_seconds','Ожидание конца реплики, с']];
function cancellation(j){
  if(j.state==='waiting'&&['initial','retry'].includes(j.basis))return 'cancel_waiting';
  if(['waiting','held','reserved','admitted'].includes(j.state)&&['schedule_date','callback_evening'].includes(j.basis))return 'cancel_slot';
  return null;
}
function promisePanel(q) {
  const promises=list(q.promises);
  if(!promises.length)return '';
  return panel('Обещанные звонки',table(['Получатель','Время звонка','Крайний срок','Защита мощности','Риск'],
    promises.map(v=>{
      const job=q.jobs.find(j=>j.job_id===v.job_id);
      const c=q.contacts.find(c=>c.contact_id===job?.contact_id);
      return [esc(c?.enterprise||c?.phone||job?.contact_id||'—'),esc(date(v.due_at)),esc(date(v.deadline)),
        v.protected?pill('Защищена','green'):'Не зарезервирована',v.at_risk?pill('Под риском','red'):'Не выявлен'];
    })),`По состоянию на ${date(q.now)}.`);
}
async function loadQueue(){
  S.queue=await api(campaign('/queue')+(S.run?'?run_id='+enc(S.run):''));
  S.run=S.queue.run_id||'';
  S.checked=new Set(S.queue.contacts.filter(c=>!c.blocked&&S.checked.has(c.contact_id)).map(c=>c.contact_id));
}
async function command(kind,opts) {
  const q=S.queue;
  const body={kind,command_id:uuid(),...(kind==='start'?{version:0}:{version:q.version,run_id:q.run_id}),...opts};
  const receipt=await api(campaign('/commands'),'POST',body);
  if(receipt.run_id)S.run=receipt.run_id;
  await loadQueue();
  const tree=await api('/tree');
  for(const item of S.tree.managers){
    const live=tree.managers.find(m=>m.id===item.id);
    if(live)item.usage=live.usage;
  }
  S.tab='queue';render();
  if(!['ok','applied','accepted','created','started','updated'].includes(receipt.outcome)){
    dialog('Ответ диспетчера',details(receipt));return false;
  }
  flash('Команда принята · '+word(receipt.outcome));
}
function pauseDialog(kind){
  const q=S.queue, managerID=q.manager_id;
  const display=id=>{
    const manager=S.tree.managers.find(m=>m.id===id);
    return manager?'«'+manager.name+'» · '+manager.id:(id||'не определён');
  };
  const allowed=!!managerID&&q.manager_pause_allowed===true&&managerID===q.current_manager_id&&managerID===S.manager.id;
  const scope=box('Область команды',`<select name="level">
    <option value="run">Только текущий запуск</option>
    <option value="campaign">Вся кампания</option>
    <option value="manager" ${allowed?'':'disabled'}>Все кампании менеджера</option></select>`);
  const explanation=allowed?'<p>Для уровня «Все кампании менеджера» команда затронет все кампании этого профиля.</p>':
    `<p id="manager-pause-locked" class="hint">Сейчас кампания назначена менеджеру ${esc(display(q.current_manager_id))}.
    Управление всеми кампаниями менеджера недоступно. Откройте актуальный запуск у действующего менеджера.</p>`;
  dialog(kind==='pause'?'Приостановить работу':'Возобновить работу',
    scope+`<p>Кампания «${esc(S.c.name)}» · запуск ${esc(q.run_id)}.</p>
    <p>Менеджер этого запуска ${esc(display(managerID))}.</p>`+explanation+
    '<p>Остальные ограничения продолжат действовать.</p>','Подтвердить',data=>{
      const level=data.get('level');
      if(!['run','campaign','manager'].includes(level)||q!==S.queue||level==='manager'&&!allowed)
        throw Error('Область команды изменилась. Откройте очередь заново.');
      return command(kind,{level,...(level==='manager'?{manager_id:managerID}:{})});
    });
}
const plainFilters=(filters=S.filters)=>Object.fromEntries(Object.entries(filters).filter(([,v])=>v!==''&&v!=null));
async function getResults(filters=S.filters) {
  const filter=new URLSearchParams(plainFilters(filters));
  const published=!!S.c.published_version;
  if(published)filter.set('snapshot','true');
  try{
    const [results,refusals]=await Promise.all([api(campaign('/results?'+filter)),api(campaign('/refusals'))]);
    if(!Array.isArray(results.rows)||!Array.isArray(refusals.rows)||
       (published&&(typeof results.snapshot_version!=='string'||!/^[a-f0-9]{64}$/.test(results.snapshot_version))))
      throw Error('Сервер не подтвердил версию выборки.');
    Object.assign(S,{filters,rows:results.rows,total:results.total,refusals:refusals.rows,resultError:null,
      resultSnapshot:published?{cid:S.c.id,version:results.snapshot_version}:null});
  }catch(error){
    Object.assign(S,{filters:{},rows:[],refusals:[],total:0,resultSnapshot:null,resultError:error.message||'Нет ответа от сервера.'});
  }
}
function filterChanged(){
  const form=$('#dialog[open] [data-filters]');
  if(S.page===2&&S.mode!=='refusals'&&$('#search')&&$('#search').value!==(S.filters.q||''))return true;
  if(!form)return false;
  const draft=plainFilters(Object.fromEntries(new FormData(form))), applied=plainFilters();
  return [...Object.keys(draft),...Object.keys(applied)].some(k=>draft[k]!==applied[k]);
}
const axes=['technical_status','stage','next_action','refusal_status'];
const axisNames={technical_status:['line'],business_outcome:['outcome','business','stage'],next_action:['action'],stage:['funnel_stage'],refusal_status:['activity']};
const val=(r,k)=>{
  const candidates=Object.hasOwn(axisNames,k)?[k,...axisNames[k]]:[k];
  const direct=candidates.flatMap(key=>[r[key],r.axes?.[key]]).find(v=>v!==undefined);
  const v=direct!==undefined?direct:r.fields?.[k]??r.tables?.[k]??r.card?.[k];
  return v&&typeof v==='object'&&Object.hasOwn(v,'value')?v.value:v;
};
function fact(cell,aid) {
  if(cell==null||typeof cell!=='object'||!Object.hasOwn(cell,'value'))return details(cell);
  const links=[cell.source].flat().filter(Boolean).map(s=>{
    const ref=typeof s==='string'?{attempt_id:aid,source_id:s}:s;
    return ref.source_id?button('fact-source','Источник','',JSON.stringify([ref.attempt_id||aid,ref.source_id]),'small flat'):'';
  });
  return `<span class="fact">${details(cell.value)} ${esc(cell.unit||'')}</span>`+
    (cell.status?`<span class="muted">${esc(word(cell.status))}</span>`:'')+links.join('');
}
const who=r=>val(r,'enterprise')||r.phone_e164||r.phone||r.contact_id||r.attempt_id||'Без названия';
function duration(ms){
  return ms==null?'—':Math.floor(ms/60000)+':'+String(Math.floor(ms/1000)%60).padStart(2,'0');
}
const recordingNames={ready:'Запись готова',pending:'Запись готовится',unavailable:'Материал недоступен',no_answer:'Не было ответа'};
function evidenceTimeline(a){
  const origin=Date.parse(a.started_at);
  const items=[];
  for(const [stamp,title] of [['started_at','Начало попытки'],['ringing_at','Гудки'],['answered_at','Ответ'],['ended_at','Завершение']])
    if(a[stamp])items.push({at:Date.parse(a[stamp]),label:title});
  for(const [listKey,title] of [['admissions','Допуск'],['line_events','Линия'],['events','Событие'],['tools','Операция']]){
    for(const entry of list(a[listKey])){
      const at=entry.occurred_at?Date.parse(entry.occurred_at):Number.isFinite(entry.at_ms)?origin+entry.at_ms:NaN;
      const label=word(entry.kind||entry.decision||entry.tool_id||entry.status||entry.event_id);
      items.push({at,label:title+(label?' · '+label:''),entry});
    }
  }
  if(!items.length)return '<p class="hint">События пока не поступили.</p>';
  const content=items.sort((a,b)=>(Number.isFinite(a.at)?a.at:Infinity)-(Number.isFinite(b.at)?b.at:Infinity)).map(row=>{
    const stamp=Number.isFinite(row.at)?date(new Date(row.at)):'Нет времени';
    const label=`<time>${esc(stamp)}</time><span>${esc(row.label)}</span>`;
    return `<li>${row.entry?`<details><summary>${label}</summary>${details(row.entry)}</details>`:label}</li>`;
  });
  return `<ol class="timeline">${content.join('')}</ol>`;
}
function attemptInfo(name,value){
  let absent='';
  if(name==='Итог')absent='Итог ещё не поступил.';
  if(name==='Отказ')absent='Отказ не зарегистрирован.';
  return `<details><summary>${name}</summary>${value==null&&absent?`<p>${absent}</p>`:details(value)}</details>`;
}
function historicalTables(fields,rows){
  const map=new Map(fields.filter(f=>f.type==='array<object>').map(f=>[f.key,{...f,fields:[...f.fields]}]));
  for(const r of rows){
    for(const [key,items] of Object.entries(r.tables||{})){
      if(!map.has(key))map.set(key,{key,fields:[]});
      const record=map.get(key);
      const known=new Set(record.fields.map(f=>f.key));
      for(const row of list(items))for(const name of Object.keys(row.fields||{})){
        if(!known.has(name)){record.fields.push({key:name});known.add(name);}
      }
    }
  }
  return [...map.values()];
}
function trackView(a,n){
  const audio=a.recording_state==='ready'&&list(a.tracks).length?a.tracks.map((t,i)=>
    `<label class="audio">${icon('wave')}${t.direction==='in'?'Собеседник':'Менеджер'}
    <audio controls preload="none" id="audio-${n}-${i}" src="/api${campaign('/attempts/'+enc(a.attempt_id)+'/audio/'+enc(t.track_id))}"></audio></label>`).join(''):
    `<p>${esc(recordingNames[a.recording_state]||'Материал недоступен')}</p>`;
  const script=list(a.utterances).map((u,index)=>{
    const track=list(a.tracks).findIndex(t=>t.track_id===u.track_id);
    const offset=u.audio_start_ms??(u.start_ms-(a.tracks[track]?.start_ms||0));
    return `<div class="utterance" tabindex="-1" id="line-${n}-${index}">${button('seek',duration(u.start_ms),'',n+':'+track+':'+offset,'flat small',
      track===-1||a.recording_state!=='ready'?'disabled':'')}<div><strong>${esc(word(u.speaker))}</strong><p>${esc(u.text)}</p></div></div>`;
  }).join('');
  const top=`<div class="meta">${stage(a.status)}${pill(a.phone_e164||'Номер недоступен')}${pill('План · '+(a.plan_version??'—'))}${pill('Запуск · '+(a.run_version??'—'))}${pill(recordingNames[a.recording_state]||'Материал недоступен')}</div>`;
  return panel('Попытка '+a.attempt_id,top+audio+`<h3>Ход попытки</h3>${evidenceTimeline(a)}<h3>Расшифровка</h3>${script||'<p class="muted">Реплики не поступили</p>'}
    <h3>Источники цифр</h3><div class="actions">${list(a.sources).map((s,i)=>button('source',(s.kind==='tool'?'Операция ':'Цитата ')+s.source_id,'',n+':'+i,'small')).join('')||'Нет источников'}</div>
    ${[['История допуска',a.admissions],['События на линии',a.line_events],['События и команды',a.events],['Вопросы',a.questions],['Запросы API',a.tools],['Итог',a.result],['Отказ',a.refusal]].map(([k,v])=>attemptInfo(k,v)).join('')}<details><summary>Сведения о попытке</summary>${details(Object.fromEntries(Object.entries(a).filter(([k])=>!['admissions','line_events','events','tools','sources','tracks','questions','utterances','result','refusal'].includes(k))))}</details>`,
      'Контакт '+a.contact_id+' · Запуск '+a.run_id,button('unselect','Убрать','close',n,'small flat'));
}
function trainingEnabled(){
  return S.tree?.studio?.training===true;
}
function trainingUrl(sid,suffix=''){
  if(!trainingEnabled())throw Error('Тренировки не разрешены на этом сервере.');
  return campaign('/training'+(sid?'/'+enc(sid):'')+suffix);
}
function checkSession(session,sid){
  if(session?.kind!=='training'||!session.session_id||(sid&&sid!==session.session_id)||
      session.campaign_id!==S.c.id||session.synthetic!==true||session.dial!==false||session.consent!==true||
      !Array.isArray(session.operations)||session.operations.length||!Array.isArray(session.utterances))
    throw Error('Сервер не подтвердил учебный сеанс этой кампании.');
  return session;
}
async function trainingPage(sid){
  if(!trainingEnabled())throw Error('Тренировки недоступны.');
  const session=sid?checkSession(await api(trainingUrl(sid)),sid):null;
  const rows=list((await api(trainingUrl())).rows);
  Object.assign(S,{page:3,tab:'training',session,trainings:rows,selected:[],contact:null,job:null});
  render();closeTree();window.scrollTo(0,0);
}
function trainingView(){
  const session=S.session;
  if(!session){
    const rows=list(S.trainings);
    const tableView=rows.length?table(['Начало','Менеджер','Публикация','Пар реплик',''],rows.map(r=>[
      esc(date(r.started_at)),esc(S.tree.managers.find(m=>m.id===r.manager_id)?.name||r.manager_id),
      esc(r.config_version),esc(r.turn_count),button('training-open','Открыть','',r.session_id,'small')])):
      empty('Учебных записей пока нет','Для тренировки нужна опубликованная кампания.','','wave');
    return panel('Тренировки',tableView,'Вход и ответ озвучивает локальный синтезатор. Записи доступны до остановки сервера. Телефония и внешние операции не используются.',
      button('training-new','Новая тренировка','plus','','primary',S.c.published_version?'':'disabled'));
  }
  const sid=session.session_id, fields=list(session.numeric_fields);
  const title=`Публикация ${session.config_version} · Профиль ${session.manager_version} · ${date(session.started_at)}`;
  const ask=session.turn_count>=16?'<p>Сеанс завершён. Для следующих реплик создайте новую тренировку.</p>':session.config_version===S.c.published_version?
    `<form id="training-turn" class="inline">${input('Синтетическая реплика','text','','text','maxlength="180" required autocomplete="off"')}
    <button class="primary" type="submit">${icon('wave')} Озвучить и получить ответ</button></form>
    <div id="training-progress" role="status"></div><p class="hint">Используйте только вымышленные сведения. Пары реплик · ${esc(session.turn_count)} из 16. Записи доступны до остановки сервера.</p>`:
    '<p>Здесь сохранена прежняя версия кампании. Откройте новую тренировку для следующего диалога.</p>';
  const conversations=session.utterances.map((u,i)=>{
    const incoming=u.direction==='in',track=list(session.tracks).find(t=>t.track_id===u.track_id);
    const audio=track?`<audio id="training-audio-${i}" controls preload="none" aria-label="Учебная реплика ${i+1}"
      src="/api${trainingUrl(sid,'/audio/'+enc(track.track_id))}"></audio>`:'<p>Аудиозапись не поступила.</p>';
    return `<article data-direction="${incoming?'in':'out'}" class="training-line">
      <div class="row"><strong>${incoming?'Распознано из учебной реплики':'Ответ менеджера'}</strong>
      ${pill(duration(u.start_ms))}</div><p class="transcript">${esc(u.text)}</p>
      <small>${esc(u.model||'')}</small><div class="row">${audio}${incoming&&fields.length?button('training-quote','Подтвердить число','check',u.utterance_id,'small'):''}</div></article>`;
  }).join('');
  const current=list(session.fields),sources=list(session.sources);
  const row=source=>{
    const f=fields.find(field=>field.field===source.field);
    const old=sources.find(p=>p.source_id===source.replaces);
    const correction=old?`<small>Ранее · ${esc(old.value)}</small>`:'';
    return [esc(source.item_id),esc(f?.label||source.field),`<strong>${esc(source.value)} ${esc(f?.unit||'')}</strong>${correction}`,
      button('training-source','«'+source.quote+'»','wave',source.source_id,'small flat')];
  };
  const top=panel('Учебный сеанс',ask,title,button('training-list','Все тренировки','time','','small'));
  const values=panel('Подтверждённые значения',current.length?
    table(['Позиция','Поле','Значение','Цитата'],current.map(row),'training-fields'):'<p>Подтвердите число в распознанной реплике, чтобы добавить значение.</p>',
    'Исправления сохраняют ссылку на предыдущую реплику.');
  const history=sources.length?panel('История значений',
    table(['Позиция','Поле','Значение','Цитата','Состояние'],sources.map(s=>[...row(s),
      current.some(v=>v.source_id===s.source_id)?pill('Действует','green'):pill('Исправлено')]),'training-history')):'';
  return `<div id="training" data-session="${esc(sid)}">${top}
    ${panel('Запись и расшифровка',conversations||'<p>Введите первую реплику, чтобы начать диалог.</p>')}
    ${values}${history}</div>`;
}
function newTraining(){
  if(!S.c.published_version)throw Error('Сначала опубликуйте кампанию.');
  dialog('Новая тренировка',`<p>«${esc(S.c.name)}» · версия ${esc(S.c.published_version)}</p>
    <p>Менеджер и собеседник будут говорить синтетическими голосами. Текст, аудио и подтверждённые значения останутся в памяти до остановки сервера. Сеанс не попадёт в список звонков.</p>
    <label class="check"><input type="checkbox" required name="consent"> Согласен сохранить учебные записи без персональных данных</label>`,
    'Создать сеанс',async data=>{
      if(!data.has('consent'))throw Error('Подтвердите сохранение записей.');
      const session=checkSession(await api(trainingUrl(),'POST',{config_version:S.c.published_version,consent:true}));
      S.session=session;render();modal.close();$('#training-turn input')?.focus();
    });
}
async function trainingTurn(text){
  if(!trainingEnabled())throw Error('Тренировки недоступны.');
  if(!text.trim())throw Error('Введите реплику для тренировки.');
  const sid=S.session.session_id;
  const controls=$('#training-turn').elements;
  for(const el of controls)el.disabled=true;
  const status=$('#training-progress');
  status.textContent='Синтез, распознавание и подготовка ответа…';
  try{
    const reply=await api(trainingUrl(sid,'/turn'),'POST',{text:text.trim(),request_id:uuid()},false,AbortSignal.timeout(105000));
    S.session=checkSession(reply,sid);render();
    const lines=root.querySelectorAll('.training-line');
    lines[Math.max(0,lines.length-2)]?.scrollIntoView({block:'center'});
  }finally{status.textContent='';for(const el of controls)el.disabled=false;}
}
function numericRanges(text){
  const words=/\d+(?:[.,]\d+)?|(?:двадцать|тридцать|сорок|пятьдесят|шестьдесят|семьдесят|восемьдесят|девяносто)(?:\s+(?:один|одна|одно|два|две|три|четыре|пять|шесть|семь|восемь|девять))?|(?:одиннадцать|двенадцать|тринадцать|четырнадцать|пятнадцать|шестнадцать|семнадцать|восемнадцать|девятнадцать|десять|ноль|нуль|один|одна|одно|два|две|три|четыре|пять|шесть|семь|восемь|девять)/giu;
  return Array.from(text.matchAll(words)).filter(m=>!/\p{L}/u.test(text[m.index-1]||'')&&!/\p{L}/u.test(text[m.index+m[0].length]||''));
}
function sourceEditor(uid){
  const session=S.session;
  const line=session.utterances.find(u=>u.utterance_id===uid&&u.direction==='in');
  if(!line)throw Error('Нет входящей реплики для подтверждения.');
  const current=list(session.fields),names=Array.from(new Set(current.map(c=>c.item_id)));
  const options=list(session.numeric_fields).map(f=>[f.field,(f.label||f.field)+(f.unit?' · '+f.unit:'')]);
  const ranges=numericRanges(line.text);
  const presets=ranges.map(m=>button('training-range',m[0],'',m.index+':'+(m.index+m[0].length),'small')).join('');
  let span=null;
  dialog('Подтвердить число',`<p>Выберите число или выделите его в расшифровке без единицы измерения.</p>
    ${box('Реплика','<textarea id="training-text" readonly rows="3">'+esc(line.text)+'</textarea>')}
    <div class="actions">${presets}</div><p id="quote-value" aria-live="polite">Фрагмент не выбран</p>
    ${grid(select('Числовое поле','field',options,'','required')+input('Ключ позиции','item_id','','text','required list="training-items" autocomplete="off"'))}
    <datalist id="training-items">${names.map(v=>`<option value="${esc(v)}"></option>`).join('')}</datalist>
    <div id="training-replace"></div>`,
    'Сохранить значение',async data=>{
      if(!span)throw Error('Отметьте число в расшифровке.');
      const field=data.get('field'),item_id=data.get('item_id').trim();
      if(!item_id)throw Error('Укажите ключ позиции.');
      const old=current.find(s=>s.item_id===item_id&&s.field===field);
      if(old&&!data.has('replace'))throw Error('Подтвердите замену прежнего значения.');
      const payload={utterance_id:uid,field,item_id,...span,...(old?{replaces:old.source_id}:{})};
      const response=await api(trainingUrl(session.session_id,'/sources'),'POST',payload);
      S.session=checkSession(response,session.session_id);render();modal.close();
      $('.training-fields')?.scrollIntoView({block:'center'});
    });
  const form=$('#modal-form'),inputText=$('#training-text');
  function choose(start,end){
    const part=inputText.value.slice(start,end);
    span=part.trim()?{start_char:Array.from(line.text.slice(0,start)).length,end_char:Array.from(line.text.slice(0,end)).length}:null;
    $('#quote-value').textContent=span?'Выбрано · '+part:'Фрагмент не выбран';
  }
  inputText.onselect=()=>choose(inputText.selectionStart,inputText.selectionEnd);
  form.querySelectorAll('[data-act=training-range]').forEach(btn=>{
    btn.onclick=()=>{
      const [start,end]=btn.dataset.id.split(':').map(Number);
      inputText.focus();inputText.setSelectionRange(start,end);choose(start,end);
    };
  });
  const replace=()=>{
    const old=current.find(s=>s.field===form.elements.field.value&&s.item_id===form.elements.item_id.value.trim());
    $('#training-replace').innerHTML=old?`<label class="check"><input name="replace" type="checkbox" required>
      Исправить прежнее значение «${esc(old.value)}» с сохранением источника</label>`:'';
  };
  form.elements.field.onchange=replace;form.elements.item_id.oninput=replace;
}
async function inspectTrainingSource(id){
  const sid=S.session.session_id;
  const s=await api(trainingUrl(sid,'/sources/'+enc(id)));
  const u=s.utterance,i=S.session.utterances.findIndex(t=>t.utterance_id===s.utterance_id);
  if(s.source_id!==id||s.session_id!==sid||i<0||!u||u.utterance_id!==s.utterance_id||
     S.session.utterances[i].text!==u.text||u.track_id!==s.track_id||
     Array.from(u.text).slice(s.start_char,s.end_char).join('')!==s.quote)
    throw Error('Источник не соответствует текущей записи.');
  const text=Array.from(u.text);
  const citation=esc(text.slice(0,s.start_char).join(''))+'<mark>'+esc(s.quote)+'</mark>'+esc(text.slice(s.end_char).join(''));
  dialog('Источник значения',`<p>Позиция «${esc(s.item_id)}» · ${esc(S.session.numeric_fields.find(f=>f.field===s.field)?.label||s.field)} · ${esc(s.value)}</p>
    <blockquote>${citation}</blockquote><div class="actions">${button('training-play','Прослушать реплику','wave',i,'primary')}
    ${s.replaces?button('training-source','Предыдущее значение','time',s.replaces):''}</div>
    <details><summary>Адрес источника</summary>${details({session_id:sid,source_id:id,turn_id:s.turn_id,utterance_id:s.utterance_id,track_id:s.track_id})}</details>`);
}
async function trainingAction(act,id){
  if(!trainingEnabled())throw Error('Тренировки недоступны.');
  switch(act){
    case 'training-list':return trainingPage();
    case 'training-open':return trainingPage(id);
    case 'training-new':return newTraining();
    case 'training-quote':return sourceEditor(id);
    case 'training-source':return inspectTrainingSource(id);
    case 'training-play':{
      const audio=$('#training-audio-'+Number(id));
      if(!audio)throw Error('Аудиозапись недоступна.');
      modal.close();audio.scrollIntoView({block:'center'});
      audio.currentTime=Math.max(0,(S.session.utterances[id].audio_start_ms||0)/1000);
      try{await audio.play();}catch{throw Error('Не удалось воспроизвести запись.');}return;
    }
  }
}
const firstTab=page=>['dialogue','queue','board','journal'][page];
async function loadPage() {
  if(!S.c)return;
  if(S.page===0&&S.tab==='knowledge'){
    const data=await api(campaign('/knowledge'));
    S.docs=data.documents;S.c.knowledge_version=data.version;
  }
  if(S.page===1)await loadQueue();
  if(S.page===2&&S.mode!=='home')await getResults();
  if(S.page===3)S.attempts=(await api(campaign('/attempts')+(S.contact!=null?'?contact_id='+enc(S.contact):''))).rows;
}

async function navigate(change) {
  const prior={...S};
  try{
    await change();
    await loadPage();
    render(); closeTree();
    $('#content').focus({preventScroll:true});
    window.scrollTo(0,0);
  }catch(err){
    Object.assign(S,prior);
    throw err;
  }
}
async function reload(mid,cid,page=S.page,tab=firstTab(page)){
  if(priceGrant)await revokePrices(false);
  return navigate(async()=>{
    const tree=await api('/tree');
    const manager=cid?tree.managers.find(m=>m.campaigns.some(c=>c.id===cid)):
      mid?tree.managers.find(m=>m.id===mid):tree.managers[0];
    if((mid||cid)&&!manager)throw Error('Эта кампания или профиль недоступны. Выберите другой объект.');
    const selected=cid||(!mid&&manager?.campaigns[0]?.id);
    const c=selected?await api('/campaigns/'+enc(selected)):null;
    if(c&&(c.id!==selected||c.manager_id!==manager.id))throw Error('Сервер вернул другую кампанию.');
    if(!S.tree&&!query.has('screen')&&c){
      page=tree.studio?.public_demo?1:2;
      tab=tree.studio?.public_demo?'contacts':firstTab(page);
    }
    if(!S.tree&&page===1&&c&&query.get('tab')==='contacts')tab='contacts';
    Object.assign(S,{tree,manager,c,p:structuredClone(c?.profile||manager?.profile||{}),page,
      tab:c?tab:'profile',dirty:false,session:null,rental:null,rehearsal:false,trainings:[],history:[],docs:[],example:structuredClone(c?.sample||{}),
      queue:null,run:'',checked:new Set(),filters:{},mode:'home',uxDay:null,uxSearch:'',uxStatus:'',uxPage:0,uxRef:'',uxGoal:overviewGoals.get(c?.id)||'',uxMetric:0,uxDays:30,rows:[],resultSnapshot:null,resultError:null,refusals:[],attempts:[],selected:[],job:null,contact:null,importDraft:null});
    initPairs();
  });
}
function sameCampaign(tab=S.tab){
  return reload(S.manager?.id,S.c?.id,S.page,tab);
}
async function goPage(n) {
  if(!canLeave())return;
  if(!S.c)return reload(S.manager?.id,null,n);
  if(S.dirty)return reload(S.manager.id,S.c.id,n);
  await navigate(()=>Object.assign(S,{page:n,tab:firstTab(n),uxDay:null,uxPage:0,uxSearch:'',uxStatus:'',selected:[],contact:null,job:null}));
}
async function goTab(tab) {
  const switchEditor=['knowledge','simulate'].some(t=>t===S.tab||t===tab)||S.page===1;
  if(S.dirty&&switchEditor){
    if(canLeave())await sameCampaign(tab);
    return;
  }
  if(tab==='knowledge'){
    const docs=await api(campaign('/knowledge'));
    S.docs=docs.documents;S.c.knowledge_version=docs.version;
  }
  S.tab=tab;render();
}
function templateSummary(template){
  if(template==='blank')return '<span class="kicker">С чистого листа</span><p>Создайте свои поля, вопросы и правила. Доступ к справочникам выдаётся в профиле. Укажите его перед добавлением источника.</p>';
  const rental=template==='rental';
  return `<span class="kicker">${rental?'Прокат оборудования':'Закупка сельхозпродукции'}</span>
    <p>${rental?'Отдельные строки для каждой единицы техники. Уточните модель, срок аренды, дату выдачи и доставку.':'По каждой партии можно уточнить культуру, объём, цену, НДС, качество и условия отгрузки.'}</p>
    <p class="hint">${rental?'Правила направят заявку без срока на уточнение. Для выдачи требуется подтвердить наличие.':'Для справочных цен нужен опубликованный прайс. Внешний источник автоматически не подключается.'}</p>`;
}
function templates(){
  dialog('Библиотека шаблонов',`<p>Выберите готовый отраслевой шаблон или создайте менеджера с собственными полями и правилами.</p>
    <div class="template-options">${['agro','rental'].map(k=>`<article>${templateSummary(k)}${button('template-new','Выбрать «'+tpl(k)+'»','plus',k,'small')}</article>`).join('')}</div>
    <div class="row"><div><strong>Свой сценарий</strong><p class="hint">Задайте поля, вопросы и правила с нуля. Доступ к справочникам можно включить в профиле менеджера.</p></div>
      ${button('template-new','Создать с чистого листа','plus','blank','small')}</div>
    <p class="hint">В существующем профиле выберите «Новая кампания», чтобы добавить сценарий другой отрасли. Проверьте права менеджера до публикации.</p>`);
}
function createDialog(mid,chosen){

  if(!canLeave())return;
  const isManager=!mid,command_id=uuid();
  const m=S.tree.managers.find(x=>x.id===mid);
  const initial=chosen||m?.campaigns.at(-1)?.template||(m&&!m.profile.skills.length?'blank':m?.profile.skills.includes('availability')?'rental':'agro');
  dialog(isManager?'Новый ИИ-менеджер':'Новая кампания',
    (m?`<p>Менеджер · ${esc(m.name)}</p>`:'')+input(isManager?'Имя менеджера':'Название кампании','name','','text','required maxlength="120" autofocus')+
    select('Отрасль','template',[['agro','Агро · закупка продукции'],['rental','Прокат · аренда оборудования'],['blank','С чистого листа']],
      initial)+`<div id="template-preview" aria-live="polite">${templateSummary(initial)}</div>`+
    '<p class="hint">Поля и правила можно менять в черновике. Другие кампании сохранят свои настройки и историю.</p>',
    isManager?'Создать менеджера':'Создать кампанию',async data=>{
      const name=data.get('name').trim();
      if(!name)throw Error('Укажите непустое название.');
      const created=await api(isManager?'/managers':'/managers/'+enc(mid)+'/campaigns','POST',{name,template:data.get('template'),command_id});
      await reload(isManager?created.id:mid,isManager?null:created.id,0);
      modal.close();
      flash(isManager?'Менеджер создан':'Черновик кампании создан');
    });
  $('#modal-form [name=template]').onchange=e=>{$('#template-preview').innerHTML=templateSummary(e.target.value);};
}
async function save() {
  const invalid=root.querySelector('[data-bind]:invalid,[data-pair]:invalid');
  if(invalid){invalid.reportValidity();return false;}
  if(!S.c){
    if(S.tree.studio?.tts&&!list(S.tree.studio.voices).includes(S.p.voice))throw Error('Выберите голос из подключённых к серверу.');
    await api('/managers/'+enc(S.manager.id),'PUT',{version:S.manager.version,profile:S.p});
  }else if(S.tab==='knowledge'){
    await api(campaign('/knowledge'),'POST',{version:S.c.knowledge_version,documents:S.docs});
  }else{
    applyPairs();
    const optional=list(S.c.blocks.dialogue.optional_questions);
    const available=optional.length&&optionalFields();
    if(optional.some(q=>available.get(q.path)!==q.text))
      throw Error('В разделе «Поля карточки» обновите или удалите условные вопросы для изменённых полей.');
    await api(campaign(''),'PUT',{version:S.c.version,name:S.c.name,blocks:S.c.blocks});
  }
  S.dirty=false;
  await sameCampaign();
  flash(S.c?(S.tab==='knowledge'?'База знаний сохранена':'Черновик сохранён'):'Профиль сохранён');
  return true;
}
async function reassign(){
  if(S.dirty&&!(await save()))return;
  const {managers}=await api('/tree');
  const alternatives=managers.filter(m=>m.id!==S.manager.id);
  if(!alternatives.length){
    dialog('Смена менеджера','<p>Для смены назначения нужен ещё один профиль. Создайте его в списке менеджеров.</p>');
    return;
  }
  const did=S.c.blocks.delivery.did,skills=[...new Set(S.c.blocks.actions.tools.map(t=>t.skill))];
  const conflicts=m=>[...(!m.profile.dids.includes(did)?['Нет доступа к номеру']:[]),
    ...skills.filter(s=>!m.profile.skills.includes(s)).map(s=>'Нет навыка '+s+' («'+word(s)+'»)')];
  const compatible=alternatives.filter(m=>!conflicts(m).length);
  const explain=`<p>Сейчас кампания назначена менеджеру «${esc(S.manager.name)}». Линия ${esc(S.c.blocks.delivery.line_id)}, номер ${esc(did)}.</p>
    <p>Профиль сменится только после подтверждения публикации. Предыдущие звонки сохранят исходного менеджера.</p>`+
    (S.c.can_reassign===false?'<p>Есть незавершённые проверки или попытки. В предпросмотре можно уточнить причину блокировки.</p>':'');
  const overview=table(['Менеджер','Профиль','Права'],alternatives.map(m=>[esc(m.name),esc(m.version),
    conflicts(m).length?esc(conflicts(m).join(', ')):pill('Подходит','green')]));
  if(!compatible.length)return dialog('Смена менеджера',explain+overview+'<p>Проверьте права других менеджеров либо номер и навыки кампании.</p>');
  dialog('Смена менеджера',explain+overview+select('Новый менеджер','target',compatible.map(m=>[m.id,m.name+' · версия '+m.version])),
    'Проверить публикацию',async data=>{
      const target=compatible.find(m=>m.id===data.get('target'));
      if(!target)throw Error('Выберите совместимый профиль.');
      await publish(target);return false;
    });
}
async function publish(target=null){
  if(S.dirty&&!(await save()))return;
  const keys=fields=>fields.flatMap(f=>[f.key,...list(f.fields).map(c=>f.key+'/'+c.key)]);
  const old=keys(list(S.c.published_fields)),now=keys(S.c.blocks.schema.fields);
  const missing=old.filter(key=>!now.includes(key)),added=now.filter(key=>!old.includes(key));
  if(!missing.length)return previewPublish({},target);
  if(added.length<missing.length)throw Error('Для каждого исчезнувшего поля нужна отдельная замена. Добавьте поля с новыми ключами.');
  dialog('Сопоставление полей','<p>Для каждого прежнего ключа выберите замену в черновике. История сохранит исходный ключ.</p>'+
    missing.map((k,i)=>select('Вместо '+k,'map'+i,[['','Выберите поле'],...added],'','required')).join(''),
    'Проверить публикацию',async data=>{
      const mapping=Object.fromEntries(missing.map((k,i)=>[k,data.get('map'+i)]));
      if(new Set(Object.values(mapping)).size!==missing.length)throw Error('Не назначайте одну замену разным полям.');
      await previewPublish(mapping,target);return false;
    });
}
async function previewPublish(field_mapping,target=null){
  const payload={version:S.c.version,manager_version:target?.version??S.c.manager_version,field_mapping};
  if(target)payload.manager_id=target.id;
  const preview=await api(campaign('/preview'),'POST',payload);
  const review=list(preview.job_review);
  const reviewList=review.map(r=>({...r,reason:word(r.reason),state:word(r.state)}));
  if(preview.blocked)return dialog('Публикация заблокирована',
    '<p>Завершите активные попытки и проверьте спорные задания. Прежняя публикация сохранена.</p>'+details(reviewList));
  if(!preview.token)throw Error('Сервер не подтвердил предпросмотр.');
  const id=uuid(),campaignNames=new Map(S.tree.managers.flatMap(m=>[[m.id,m.name],...m.campaigns.map(c=>[c.id,c.name])]));
  const namesById=key=>campaignNames.get(key)||key;
  const groups=(data,title)=>`<h3>${title}</h3>`+
    Object.entries(data||{}).map(([k,v])=>`<details><summary>${esc(namesById(k))}</summary>${details(v)}</details>`).join('');
  dialog('Публикация кампании',`<p>«${esc(S.c.name)}» · черновик ${esc(S.c.version)} · профиль ${esc(payload.manager_version)}</p>
    ${target?`<p><strong>${esc(S.manager.name)} → ${esc(target.name)}</strong></p><p>После подтверждения назначение и параметры будут опубликованы вместе.</p>`:''}
    ${window.managerAssistant?.layers(preview.profile_layers)||''}
    <h3>Затронутые кампании</h3>${details(list(preview.affected).map(namesById))}
    <h3>Затронутые задания</h3>${target&&review.length?'<p>Незавершённые планы будут остановлены и переданы на разбор. Новые задания получит выбранный менеджер.</p>':''}
    ${details(review.length?reviewList:preview.affected_jobs||[])}
    ${groups(preview.diff,'Изменения')}${groups(preview.sources,'Источники настроек')}
    ${groups(preview.effective,'Действующие значения после публикации')}`,'Подтвердить публикацию',async()=>{
      await api(campaign('/publish'),'POST',{token:preview.token,command_id:id});
      modal.close();await sameCampaign();flash('Кампания опубликована');
    });
}
function newField() {
  return {key:'',label:'',type:'string',required_before_call:false,ask_in_call:false,required_for_completion:false};
}
function editView(focusPath){
  editorBeforeEdit(focusPath);
  markDirty(!S.c?'profile':S.tab==='knowledge'?'knowledge':'campaign');
  render();
  if(focusPath){
    const target=[...root.querySelectorAll('[data-bind]')].find(x=>x.dataset.bind===focusPath);
    if(target){target.focus({preventScroll:true});target.scrollIntoView({block:'center'});}
  }
}
function deleteAt(path) {
  const i=path.lastIndexOf('.');
  get(path.slice(0,i)).splice(Number(path.slice(i+1)),1);
}
function addRule(key){
  const first=allFields().find(([k])=>k);
  if(!first)throw Error('Сначала добавьте поле карточки и укажите ключ.');
  const f=S.c.blocks.funnel;
  const rule={rule_id:'',when:{field:first[0],op:ops(first[0]).at(-1)}};
  if(key==='rules')rule.stage=f.stages[0];else rule.next_action='manager_review';
  (f[key]??=[]).push(rule);
  editView('c.blocks.funnel.'+key+'.'+(f[key].length-1)+'.rule_id');
}
function addTool(){
  const index=S.c.blocks.actions.tools.length;
  S.c.blocks.actions.tools.push({id:'',skill:S.p.skills[0]||'',kind:'rest',mode:'read',method:'GET',url:'',
    secret_ref:'',inputs:[],params:{},result_paths:{},success_status:'',consent_required:false,retry_policy:'none',
    idempotency_header:null,conflict_policy:'stop'});
  const p='c.blocks.actions.tools.'+index;
  S.pairs[p+'.params']=[];S.pairs[p+'.result_paths']=[['status','']];
  editView(p+'.id');
}
function deleteTool(i){
  if(!confirm('Удалить инструмент из черновика?'))return;
  const old=S.pairs;
  S.c.blocks.actions.tools.splice(i,1);
  S.pairs=Object.fromEntries(Object.entries(old).filter(([k])=>!k.startsWith('c.blocks.actions.tools.')));
  S.c.blocks.actions.tools.forEach((tool,n)=>{
    if(!("id" in tool))return;
    for(const key of pairKeys(tool))S.pairs[`c.blocks.actions.tools.${n}.${key}`]=old[`c.blocks.actions.tools.${n>=i?n+1:n}.${key}`];
  });
  editView();
}
async function download(format){
  const snapshot=S.resultSnapshot;
  if(S.page!==2||S.resultError||!snapshot||snapshot.cid!==S.c.id||!['json','csv'].includes(format)||filterChanged())
    throw Error('Перед выгрузкой обновите результаты и примените фильтры.');
  const filter=new URLSearchParams({format,snapshot_version:snapshot.version});
  const blob=await api(campaign('/export?'+filter),'GET',undefined,true);
  if(!blob.size)throw Error('Сервер вернул пустой файл.');
  const url=URL.createObjectURL(blob),a=document.createElement('a');
  a.href=url;a.download='agrobot-'+S.c.id+'.'+(format==='csv'?'zip':'json');a.click();
  setTimeout(()=>URL.revokeObjectURL(url),60000);
}
async function openAttempt(id,compare=false) {
  const record=await api(campaign('/attempts/'+enc(id)));
  if(record.campaign_id!==S.c.id||record.attempt_id!==id)throw Error('Попытка принадлежит другой кампании.');
  if(modal.open)modal.close();
  if(S.page!==3)await navigate(()=>Object.assign(S,{page:3,tab:'journal',contact:null,job:null}));
  S.selected=compare?[S.selected[0],record]:[record];render();$('#tracks').scrollIntoView({block:'start'});
}
async function seeSource(aid,sid){
  const evidence=await api(campaign(`/attempts/${enc(aid)}/sources/${enc(sid)}`));
  if(evidence.campaign_id!==S.c.id||evidence.attempt_id!==aid)throw Error('Источник относится к другой попытке.');
  if(evidence.source_id!==sid)throw Error('Источник не соответствует выбранному значению.');
  return uxCall(aid,evidence);
}
function changeData(input) {
  const {bind:path,kind,array,pair,index,column,contact}=input.dataset;
  if(contact!==undefined){
    const c=S.queue.contacts.find(v=>String(v.contact_id)===contact);
    if(c&&!c.blocked){if(input.checked)S.checked.add(c.contact_id);else S.checked.delete(c.contact_id);}
    const all=$('#check-all');
    if(all)all.checked=S.queue.contacts.every(v=>v.blocked||S.checked.has(v.contact_id));
    return;
  }
  if(!path&&!array&&!pair)return;
  input.removeAttribute('aria-invalid');
  markDirty(!S.c?'profile':S.tab==='knowledge'?'knowledge':'campaign');
  if(array){
    const value=array.endsWith('.days')?Number(input.value):input.value;
    const values=get(array).filter(v=>v!==value);
    if(input.checked)values.push(value);
    set(array,values);
    if(array==='p.dids'){
      if(!values.includes(S.p.default_did))S.p.default_did=values[0]||'';
      render();
    }
    return;
  }
  if(pair){S.pairs[pair][index][column]=input.value;return;}
  const val=kind==='check'?input.checked:kind==='number'?input.value===''?null:Number(input.value):
    kind==='list'?input.value.split(',').map(x=>x.trim()).filter(Boolean):input.value;
  const parent=get(path.slice(0,path.lastIndexOf('.')));
  if(path.endsWith('.when.value')&&['true','false'].includes(val)
      && allFields().find(([k])=>k===parent.field)?.[1].type==='boolean')set(path,val==='true');
  else set(path,val);
  if(['question','readback','unit_aliases','branch_values','confirmation','busy_rule_id','positions_field','option_id'].includes(path.split('.').at(-1))&&(!val||!val.length))delete parent[path.split('.').at(-1)];
  if(path.endsWith('.lookup.table')){
    if(!val){delete parent.table;delete parent.columns;}else parent.columns??=[];
    render();
  }else if(path.endsWith('.confirmation')){
    if(val==='none')delete parent.readback;
    render();
  }else if(path.endsWith('.type')){
    if(val!=='number')delete parent.unit_aliases;
    if(val!=='string')delete parent.branch_values;
    if(val==='array<object>')for(const k of ['question','confirmation','unit','readback'])delete parent[k];
    if(val==='enum')parent.options??=[];else delete parent.options;
    if(val==='array<object>')parent.fields??=[];else delete parent.fields;
    render();
  }else if(path.endsWith('.mode')){
    const write=val==='write';
    if(write&&parent.lookup){
      delete parent.lookup;
      for(const name of Object.keys(S.pairs))if(name.startsWith(path.slice(0,-5)+'.lookup.'))delete S.pairs[name];
    }
    Object.assign(parent,{method:write?'POST':'GET',consent_required:write,idempotency_header:write?'Idempotency-Key':null,retry_policy:'none'});
    const values=S.pairs[path.slice(0,-5)+'.result_paths'];
    if(write&&!values.some(v=>v[0]==='external_id'))values.push(['external_id','']);
    if(!write)delete parent.verification;
    render();
  }else if(path.endsWith('.when.op')||path.endsWith('.when.field')){
    if(path.endsWith('.field'))parent.op=ops(val).at(-1);
    if(parent.op!=='eq')delete parent.value;
    else{
      const f=allFields().find(([k])=>k===parent.field)?.[1];
      parent.value=f?.type==='boolean'?true:f?.type==='enum'?f.options[0]:f?.type==='number'?null:'';
    }
    render();
  }
}
async function handle(act,id,b) {
  if(b?.closest('.ux-menu'))modal.close();
  if(b?.closest('#sidebar'))closeTree();
  if(act.startsWith('ed-'))return editorAction(act,id,b);
  if(act.startsWith('q-'))return queueAction(act,id,b);
  if(act.startsWith('ux-'))return shellAction(act,id,b);
  if(act==='browser-refresh')return b?.closest('.bp-confirm')
    ?browserPhoneView?.confirmCall(b.form):browserPhoneView?.refresh();
  if(act==='browser-stop')return browserPhoneView?.stop(id);
  if(act==='browser-report')return browserPhoneView?.report(id);
  if(act.startsWith('training-'))return trainingAction(act,id);
  switch(act){
    case 'journal-mode':return id==='training'?trainingPage():goPage(3);
    case 'tree':$('#sidebar').showModal();for(const t of document.querySelectorAll('.toggle'))t.setAttribute('aria-expanded','true');return;
    case 'close':modal.close();return;
    case 'refresh':{
      if(!canLeave())return;
      if(S.c&&S.page===3&&S.tab==='training')return trainingPage(S.session?.session_id);
      if(S.c&&S.page===3){
        const records=await Promise.all(S.selected.map(a=>api(campaign('/attempts/'+enc(a.attempt_id)))));
        await loadPage();
        S.selected=records;
        render();return;
      }
      if(S.c&&S.page===2){if(S.mode!=='home')await getResults();render();return;}
      if(S.c&&S.page===1&&!S.dirty&&S.tab!=='delivery'){await loadQueue();render();return;}
      await sameCampaign();return;
    }
    case 'page':if(S.tree)await goPage(Number(id));return;
    case 'manager':if(canLeave())await reload(id,null,0);return;
    case 'campaign':if(canLeave())await reload(null,id,S.page);return;
    case 'templates':return templates();
    case 'template-new':return createDialog(undefined,id);
    case 'new-manager':return createDialog();
    case 'new-campaign':return createDialog(id);
    case 'restore-draft':{
      if(S.dirty)throw Error('Сначала сохраните черновик.');
      if(!confirm(id==='agro-migration'?'Дополнить черновик полями сверки прежнего шаблона?':'Заменить черновик и справочники кампании выбранной версией?'))return;
      await api(campaign('/restore-draft'),'POST',{version:S.c.version,knowledge_version:S.c.knowledge_version,
        target:id==='agro-migration'?id:Number(id)});
      await sameCampaign();flash('Черновик подготовлен. Проверьте и опубликуйте его.');return;
    }
    case 'save':return save();
    case 'publish':return publish();
    case 'reassign':return reassign();
    case 'tab':return goTab(id);
    case 'optional-edit':return editOptionalQuestion(id);
    case 'optional-remove':S.c.blocks.dialogue.optional_questions.splice(Number(id),1);return editView();
    case 'add-pair':S.pairs[id].push(['','']);return editView();
    case 'remove-pair':{const [key,index]=id.split(':');S.pairs[key].splice(Number(index),1);return editView();}
    case 'remove':
      if(confirm('Удалить запись? Изменение вступит в силу после сохранения.')){deleteAt(id);editView();}
      return;
    case 'add-field':get(id).push(newField());return editView(id+'.'+(get(id).length-1)+'.label');
    case 'delete-field':{
      const f=get(id),parent=id.split('.fields.').length>2?get(id.split('.fields.').slice(0,-1).join('.fields.')):null;
      const key=parent?parent.key+'.'+f.key:f.key;
      const deps=Object.entries(S.c.dependencies||{}).filter(([k])=>k===key||k.startsWith(key+'.')).flatMap(([,links])=>links);
      dialog('Удаление поля',`<p>Удалить «${esc(f.label||f.key)}» из черновика?</p>
        <h3>Зависимости</h3>${details(deps)}<p>Перед публикацией проверьте все связанные правила и инструменты.</p>`,
        'Удалить поле',()=>{deleteAt(id);editView();});return;
    }
    case 'add-stage':S.c.blocks.funnel.stages.push('');return editView();
    case 'move-stage':{
      const a=S.c.blocks.funnel.stages,i=Number(id);[a[i-1],a[i]]=[a[i],a[i-1]];return editView();
    }
    case 'add-rule':return addRule(id);
    case 'add-tool':return addTool();
    case 'add-knowledge-tool':{
      const index=S.c.blocks.actions.tools.length;
      S.c.blocks.actions.tools.push({id:'',skill:S.p.skills[0]||'',kind:'knowledge',mode:'read',inputs:[],
        lookup:{source_id:'',match:{},speak:{},types:{}}});
      for(const k of ['match','speak','types'])S.pairs[`c.blocks.actions.tools.${index}.lookup.${k}`]=[];
      return editView('c.blocks.actions.tools.'+index+'.id');
    }
    case 'lookup-on':case 'lookup-off':{
      const t=S.c.blocks.actions.tools[id];
      if(act==='lookup-on')t.lookup={match:{},speak:{},types:{}};else delete t.lookup;
      for(const k of ['match','speak','types']){
        const path=`c.blocks.actions.tools.${id}.lookup.${k}`;
        if(t.lookup)S.pairs[path]=[];else delete S.pairs[path];
      }
      return editView();
    }
    case 'time-on':case 'time-off':{
      const lookup=S.c.blocks.actions.tools[id].lookup;
      if(act==='time-on')lookup.time={date:'',timezone:'',start:''};else delete lookup.time;
      return editView();
    }
    case 'delete-tool':return deleteTool(Number(id));
    case 'add-doc':S.docs.push({id:'',format:'md',content:'',commercial:false});return editView('docs.'+(S.docs.length-1)+'.id');
    case 'sample-add':case 'sample-delete':{
      const [i,j]=id.split(':');
      const f=publishedFields()[i];readSample();
      if(act==='sample-add')S.example[f.key].push({item_id:uuid()});
      else S.example[f.key].splice(j,1);
      return render();
    }
    case 'stock-new':return stockEditor();
    case 'stock-add':return addStockLine();
    case 'stock-remove':{
      const area=$('#stock-list');
      if(!area||area.children.length<=1)throw Error('Нужна хотя бы одна модель.');
      Array.from(area.children).find(el=>el.dataset.row===id)?.remove();return;
    }
    case 'rehearsal':return switchRehearsal();
    case 'scenario-input':{
      if(!S.rehearsal||!Object.hasOwn(scenarioQuestions,id))return;
      const input=$('#dialogue-form textarea');
      if(input.value.trim()&&!confirm('Заменить текущую реплику выбранным вопросом?'))return;
      $('#recognized').replaceChildren();input.value=scenarioQuestions[id];input.focus();return;
    }
    case 'stock-journal':return stockJournal();
    case 'price-preview':return previewPrices();
    case 'price-reset':await revokePrices();flash('Разрешение на цены отозвано');return;
    case 'speak-answer':return previewVoice(S.history[id].assistant,S.history[id]);
    case 'clear-history':await revokePrices();updateRental(null);S.history=[];$('#conversation').replaceChildren();$('#recognized').replaceChildren();
      $('#dialogue-form').reset();releasePreview();$('#preview-audio').replaceChildren();return;
    case 'import':return qImportBox();
    case 'start':return qStartDialog();
    case 'active-run':S.run=id;await loadQueue();S.tab='queue';return render();
    case 'pause':case 'resume':return pauseDialog(act);
    case 'cancel-slot':{
      const job=S.queue.jobs[id];
      const kind=cancellation(job);
      if(!kind)throw Error('Это задание больше нельзя отменить. Обновите очередь.');
      const label=kind==='cancel_slot'?'Отменить обещанный звонок':'Отменить задание';
      dialog(label+'?',details(job),label,()=>command(kind,{job_id:job.job_id}));return;
    }
    case 'limit':{
      const r=S.queue.resources[id];
      dialog('Лимит ресурса',`<p>${esc(word(r.kind||r.resource_key))} · занято ${esc(r.used)}</p>`+input('Новый предел','limit',r.limit,'number','min="1" step="1" required'),
        'Сохранить',data=>command('set_limit',{resource_key:r.resource_key,resource_version:r.version,limit:Number(data.get('limit'))}));return;
    }
    case 'job':{
      const job=S.queue.jobs[id];
      await navigate(()=>Object.assign(S,{page:3,tab:'journal',uxPage:0,uxDay:null,uxStatus:'',uxSearch:'',job,contact:job.contact_id,selected:[]}));return;
    }
    case 'clear-job':S.job=null;return render();
    case 'mode':
      if(id===S.mode)return;
      if(id!=='home'&&(S.mode==='home'||S.resultError))await getResults();
      S.mode=id;return render();
    case 'retry-results':case 'reset-filters':if(modal.open)modal.close();await getResults({});return render();
    case 'export':await download(id);modal.close();return;
    case 'result':return uxResultDetails(S.rows[id],'Карточка · '+who(S.rows[id]));
    case 'refusal':return uxResultDetails(S.refusals[id],'Отказ · '+who(S.refusals[id]));
    case 'contact-history':case 'all-calls':
      if(modal.open)modal.close();
      return navigate(()=>Object.assign(S,{page:3,contact:act==='contact-history'?id:null,uxPage:0,uxSearch:'',uxDay:null,uxStatus:'',tab:'journal',selected:[],job:null}));
    case 'attempt':return uxCall(id);
    case 'compare':return openAttempt(id,true);
    case 'unselect':S.selected.splice(Number(id),1);return render();
    case 'fact-source':return seeSource(...JSON.parse(id));
    case 'show-quote':{
      const [aid,uid]=JSON.parse(id);
      let n=S.selected.findIndex(a=>a.attempt_id===aid);
      if(n===-1){await openAttempt(aid);n=0;}
      if(modal.open)modal.close();
      const index=S.selected[n].utterances.findIndex(u=>u.utterance_id===uid);
      const line=$('#line-'+n+'-'+index);
      if(!line)throw Error('Реплика недоступна в этой версии расшифровки.');
      line.focus({preventScroll:true});line.scrollIntoView({block:'center'});
      const seek=line.querySelector('[data-act=seek]:enabled');
      if(seek)return handle('seek',seek.dataset.id);
      flash('Реплика найдена. Запись недоступна.');return;
    }
    case 'source':{
      const [n,i]=id.split(':'),a=S.selected[n];return seeSource(a.attempt_id,a.sources[i].source_id);
    }
    case 'seek':{
      const [n,i,ms]=id.split(':').map(Number),audio=$('#audio-'+n+'-'+i);
      if(!audio)throw Error('Дорожка недоступна.');
      for(const player of document.querySelectorAll('audio'))player.pause();
      audio.currentTime=Math.max(0,ms/1000);
      try{await audio.play();}catch{throw Error('Не удалось воспроизвести запись.');}return;
    }
  }
}
document.addEventListener('click',e=>{
  const btn=e.target.closest('button[data-act]');
  if(btn?.dataset.act==='cancel-dialogue'){cancelTurn();return;}
  if(btn)task(()=>handle(btn.dataset.act,btn.dataset.id,btn));
});
document.addEventListener('input',e=>{
  if(e.target.closest('#filters')){
    const changed=filterChanged();
    for(const b of root.querySelectorAll('[data-act=export]'))b.disabled=changed;
    if($('#unapplied-filters'))$('#unapplied-filters').hidden=!changed;
  }
  if(e.target.closest('#dialogue-form textarea')&&$('#accept-transcript'))$('#accept-transcript').checked=false;
  if(e.target.name==='stale_seconds'&&$('#heartbeat'))$('#heartbeat').hidden=Number(e.target.value)>10;
  if(e.target.matches('[data-bind],[data-array],[data-contact],[data-pair]')){
    try{changeData(e.target);}catch(error){report(error);}
  }
});
document.addEventListener('change',e=>{
  const el=e.target;
  if(el.id==='check-all'){
    S.checked=new Set(el.checked?S.queue.contacts.filter(c=>!c.blocked).map(c=>c.contact_id):[]);
    for(const checkbox of document.querySelectorAll('[data-contact]:enabled'))checkbox.checked=el.checked;
  }
  if(el.id==='run-picker')task(async()=>{S.run=el.value;await loadQueue();render();});
  if(el.type!=='file'||!el.files.length)return;
  task(async()=>{
    const file=el.files[0];
    if(el.id==='studio-wav'){el.value='';return transcribe(file);}
    if(file.size>3000000)throw Error('Файл больше 3 МБ. Разделите его на части.');
    const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
    if(!el.isConnected||el.closest('dialog:not([open])'))return;
    if(el.id==='contact-file'){
      const form=$('#modal-form').elements;
      form.text.value=text;form.source.value=file.name.toLowerCase().endsWith('.tsv')?'paste':'csv';
    }else{
      const format=file.name.split('.').at(-1).toLowerCase();
      if(!['csv','json','md','txt'].includes(format))throw Error('Выберите CSV, JSON, TXT или Markdown.');
      S.docs.push({id:file.name.replace(/\.[^.]+$/,''),format,content:text,commercial:false});editView();
    }
  });
});
root.addEventListener('submit',e=>{
  e.preventDefault();
  const data=Object.fromEntries(new FormData(e.target));
  task(async()=>{
    if(e.target.id==='training-turn')return trainingTurn(data.text);
    if(e.target.id==='voice-form')return previewVoice(data.text.trim());
    if(e.target.id==='dialogue-form')return sendTurn(data.text);
    if(e.target.id==='filters'){await getResults(data);render();}
    if(e.target.id==='timing'){
      const values=Object.fromEntries(Object.entries(data).map(([k,v])=>[k,Number(v)]));
      if(!confirm('Применить интервалы ко всем кампаниям владельца?'))return;
      await api(campaign('/time'),'POST',{version:S.queue.time.version,values});
      await loadQueue();render();flash('Интервалы сохранены');
    }
    if(e.target.id==='sample-form'){
      const result=await api(campaign('/simulate'),'POST',{card:readSample(),failures:Number(data.failures)});
      $('#simulation').innerHTML='<h3>Решение по карточке</h3>'+details(result);
    }
    if(e.target.id==='search-doc'){
      const result=await api(campaign('/knowledge/search'),'POST',{query:data.query,commercial:!!data.source,...(data.source?{source_id:data.source}:{})});
      $('#matches').innerHTML='<h3>Результаты поиска</h3>'+details(result.rows);
    }
  });
});
document.addEventListener('play',e=>{
  if(e.target instanceof HTMLAudioElement)for(const player of document.querySelectorAll('audio')){
    if(player!==e.target)player.pause();
  }
},true);
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!modal.open)closeTree();});
window.addEventListener('pagehide',()=>{
  const approved=forgetPrices();
  const headers={'Content-Type':'application/json'};
  if(approved||currentTurn){
    headers['X-CSRF-Token']=S.tree.csrf;
    headers['X-Studio-Session']=studioSession;
  }
  if(approved)fetch('/api/campaigns/'+enc(approved.campaign_id)+'/prices/revoke',{method:'POST',keepalive:true,...studioRequest,
    headers,
    body:JSON.stringify({price_approval:approved.price_approval})}).catch(()=>{});
  S.history=[];S.rental=null;$('#rental-card')?.replaceChildren();releasePreview();
  $('#conversation')?.replaceChildren();$('#recognized')?.replaceChildren();
  if(!currentTurn)return;
  currentTurn.discard=true;
  fetch('/api'+campaign('/dialogue/cancel'),{method:'POST',keepalive:true,...studioRequest,
    headers,
    body:JSON.stringify({request_id:currentTurn.request_id})}).catch(()=>{});
});
window.addEventListener('beforeunload',event=>{
  if(S.dirty){event.preventDefault();event.returnValue='';}
});
const paths={
plus:'M12 5v14M5 12h14',right:'m9 5 7 7-7 7',arrow:'M3 12h17m-6-6 6 6-6 6',down:'m6 9 6 6 6-6',switch:'m8 8 4-4 4 4m-8 8 4 4 4-4',menu:'M3 6h18M3 12h18M3 18h18',x:'M6 6l12 12M6 18 18 6',sun:'M12 2v2m0 16v2M2 12h2m16 0h2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0',moon:'M20 14A9 9 0 0 1 10 4a9 9 0 1 0 10 10Z',cube:'m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5m-9 5v10m-5-17 9 5',help:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M9 9a3 3 0 1 1 4.5 2.6C12.4 12.2 12 13 12 14m0 3v.1',cal:'M3 7q0-2 2-2h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2zM3 10h18M7 3v4m10-4v4',phone:'M6 3H4Q2 3 3 8q2 11 14 13 4 .5 4-2v-3l-5-2-2 2q-4-2-6-6l2-2-2-5Z',off:'M3 3l18 18M6 6H3q1 14 15 15l1-2M14 4q6 0 6 6m-6-2q2 0 2 2',ok:'m4 12 5 5L20 6',done:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0m-13 0 3 3 5-6',clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0m-9-5v5l3 2',ring:'M12 3a9 9 0 1 0 9 9h-9ZM15 2v7h7a8 8 0 0 0-7-7Z',duration:'M20 14a8 8 0 1 1-16 0 8 8 0 1 1 16 0M10 2h4m-2 12 3-4m3-2 2-2',wave:'M3 10v4m4-8v12m5-15v18m5-14v10m4-7v4',filter:'M3 5h18M6 12h12m-9 7h6',search:'M18 10a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0m-2 6 5 5',export:'M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4',doc:'M5 3h10l4 4v14H5zM9 11h6m-6 5h4M14 3v5h5',user:'M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21q0-7 8-7t8 7',warn:'M12 8v5m0 3v.1M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0',retry:'M3 4v6h6M3 10a9 9 0 1 1 1 7',chart:'M5 20V9m7 11V4m7 16v-7',edit:'M4 16 16 4q3-3 5 2L8 20l-5 1Z'}
paths.pick=paths.phone+'M14 6l2 2 5-5';
const ic=(k,cls='')=>k?`<svg class="icon ${cls}" viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[k]}"/></svg>`:'';
const btn=(a,t='',i='',css='btn',attr='')=>`<button type="button" class="${css}" data-act="${a}" ${attr}>${ic(i)}${t}</button>`;
const ib=(a,t,i,css='iconbtn')=>btn(a,'',i,css,`title="${t}" aria-label="${t}"`);
const opts=(list,x)=>list.map(([k,name])=>`<option value="${esc(k)}" ${String(k)===String(x)?'selected':''}>${esc(name)}</option>`).join('');
const pair=(n,v)=>`<div class="pair"><dt>${n}</dt><dd>${v}</dd></div>`;
const pad=n=>String(n).padStart(2,'0'),dur=s=>pad(Math.floor(s/60))+':'+pad(s%60),num=n=>n.toLocaleString('ru-RU'),pct=n=>num(+n.toFixed(1))+'%',pick=(v,l,arr,id)=>`<label class="pick">${ic('cal')}${arr.find(a=>a[0]==v)[1]}${ic('down')}<select id="${id}" aria-label="${l}">${opts(arr,v)}</select></label>`;
const mark=`<svg width="30" height="28" viewBox="0 0 30 28" aria-hidden="true"><g fill="currentColor" transform="translate(6) skewX(-15)"><path d="M0 10h3.5v13H0zm5-5h3.5v19H5zm5-4h3.5v19H10zm5 5h3.5v18H15zm5 3h3.5v9H20z"/></g></svg>`;
const brand=btn('ux-home',mark+'<b>AI</b><span class="slash">/</span>Management','','brand','aria-label="AI / Management · Обзор"');
const logoPaths=['M1 3h4l5 8 5-8h4l-9 15Z','M10 1l8 16-8-4-8 4Z','M2 2h16v5H7v11H2Zm7 7h9v9H9Z','M1 10A9 9 0 0 0 19 10ZM1 8h18A9 8 0 0 0 1 8','M1 16 9 3h5L6 16Zm7 0 7-11 4 11Z','M2 2h6v16H2ZM10 2h8v8h-8Z','M1 5h12l6 10H7ZM8 2h11v9Z','M10 1 19 10 10 19 1 10ZM10 6 6 10l4 4 4-4Z'];
const stamp=i=>`<span class="stamp"><svg viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><path fill-rule="evenodd" d="${logoPaths[i%8]}"/></svg></span>`;
function wave(){
 let paths='';
 for(let i=0;i<27;i++){
 let d='';
 for(let j=0;j<=360;j+=2){
 let en=Math.sin(Math.PI*j/360)**1.7,t=i/26,y=55+en*(Math.sin(j/44+1.9+t*2.7)*31+Math.sin(j/21-3*t)*13+(t-.5)*34);
 d+=(j?'L':'M')+j+' '+y.toFixed(2)}
 paths+=`<path fill="none" stroke="var(--line)" stroke-width=".92" opacity="${.38+Math.abs(i-13)/22}" d="${d}"/>`}
 return `<svg aria-hidden="true" viewBox="0 0 360 110" style="width:100%;margin:12px auto">${paths}</svg>`
}
const head=(name,acts='',hint='')=>`<div class="pagehead between"><div><h1>${name}</h1>${hint?'<p>'+hint+'</p>':''}</div><div class="actions">${acts}</div></div>`;
const endCell=(v='')=>`<div class="cellact">${v}${ic('right','arrow')}</div>`;

try{if(localStorage.getItem('agrobot.theme')==='light')document.documentElement.dataset.theme='light';}catch{}
const uxNav=()=>['ИИ-менеджеры и кампании','Телефония и очередь','Результаты','Журнал звонков'].map((t,i)=>btn('page',t,'','',`data-id="${i}" ${S.page===i?'aria-current="page"':''}`)).join('');
function renderHeader(){
 const dark=document.documentElement.dataset.theme==='dark',name=esc(S.c?.name||S.manager?.name||'Выбрать кампанию');
 const context=btn('tree',ic('cube','cube')+'<span class="ellipsis">'+name+'</span>'+ic('switch'),'','context toggle','aria-controls="sidebar" aria-expanded="false" aria-label="Выбрать кампанию. '+name+'"');
 const state=S.tree.studio?.dial||S.tree.studio?.browser_phone?ic('phone')+'Телефония':ic('off')+'Набор выключен';
 $('header').innerHTML=`<div class="mast flex">${brand}<span class="vline desktop"></span><div class="desktop">${context}</div><div class="flex navbar"><span class="badge">${['127.0.0.1','localhost','[::1]'].includes(location.hostname)?'Локально':'Студия'}</span><span class="flex muted sm desktop">${state}</span><span class="vline desktop"></span>${S.c?btn('ux-sim','Тест разговора','wave','btn small desktop demo-invite'):''}${ib('ux-theme',dark?'Светлая тема':'Тёмная тема',dark?'sun':'moon')}${ib('ux-help','О студии','help','iconbtn desktop')}${ib('ux-menu','Разделы','menu','mobile iconbtn')}</div></div><div class="mobile mobilebar">${context}<span class="muted state">${state}</span></div><nav id="nav" class="nav" aria-label="Разделы">${uxNav()}</nav>`;
 $('meta[name=theme-color]').content=dark?'#090909':'#fafafa';
}
function closeTree(){
 $('#sidebar').close();
 for(const b of document.querySelectorAll('.toggle'))b.setAttribute('aria-expanded','false');
}
$('#sidebar').addEventListener('close',closeTree);
function pauseDialogAudio(){for(const a of modal.querySelectorAll('audio'))a.pause();}
modal.addEventListener('cancel',pauseDialogAudio);
modal.addEventListener('beforetoggle',e=>{if(e.newState==='closed')pauseDialogAudio();});
modal.addEventListener('close',()=>{if(!modal.open)pauseDialogAudio();});
for(const d of [modal,$('#sidebar')])d.addEventListener('click',e=>{
 if(e.target!==d)return;
 const r=d.getBoundingClientRect();
 if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)d.close();
});
async function shellAction(act,id,b){
 switch(act){
 case 'ux-theme':
   document.documentElement.dataset.theme=document.documentElement.dataset.theme==='dark'?'light':'dark';
   try{localStorage.setItem('agrobot.theme',document.documentElement.dataset.theme);}catch{}
   renderHeader();$('[data-act=ux-theme]').focus({preventScroll:true});return;
 case 'ux-tree-close':return closeTree();
 case 'ux-home':
   if(S.page!==2){await goPage(2);if(S.page!==2)return;}
   S.mode='home';render();window.scrollTo(0,0);return;
 case 'ux-sim':
   if(!S.c)return;
   if(S.page!==0)await goPage(0);
   if(S.page===0)await goTab('simulate');return;
 case 'ux-diagnostics':{
   const d=await api('/diagnostics');
   dialog('Диагностика системы',`<div class="stack">${panel('Голосовые сервисы',details(d.voice))}${panel('Очередь',details(d.queue))}${panel('Post-Call',details(d.post_call))}${panel('Внешние операции',details(d.actions))}</div>`);return;
 }
 case 'ux-menu':case 'ux-help':
   dialog(act==='ux-menu'?'Разделы':'AI / Management',`<div class="ux-menu">${uxNav()}${S.c?btn('ux-sim','Тест разговора','wave'):''}${S.tree.studio?.campaign_test?btn('ux-diagnostics','Диагностика системы','chart'):''}${btn('refresh','Обновить данные','arrow')}${btn('tree','Менеджеры и кампании','cube')}</div>`);return;
 default:return uxAction(act,id,b);
 }
}


// The five campaign views project the live draft. Mutations stay in handle(),
// changeData(), save() and publish(). No draft is persisted by this view.
const editorTabs = [
  ['dialogue','Сценарий'], ['knowledge','База знаний'], ['schema','Поля карточки'],
  ['funnel','Правила'], ['tools','REST API']
];
const edButton=(act,id,label,glyph='',css='btn small',extra='')=>
  `<button type="button" class="${css}" data-act="${act}" data-id="${esc(id)}" ${extra}>${ic(glyph)}${esc(label)}</button>`;
const edOpen=(id,label='Изменить',glyph='edit')=>edButton('ed-open',id,label,glyph);
const edTitle=(title,aside='')=>`<div class="between ed-title"><h2>${esc(title)}</h2>${aside}</div>`;
const edRow=(html,aside='')=>`<div class="ed-row"><div class="grow">${html}</div>${aside}</div>`;
const edDisclosure=(title,html,key)=>`<details data-ed-details="${esc(key)}"><summary>${esc(title)}</summary><div class="stack ed-inset">${html}</div></details>`;
const edTest=(css='btn wide')=>edButton('tab','simulate','Проверить правила','wave',css,S.c.published_version?'':'disabled');
const edEntry=(path,label,type='text',rows=0)=>`<label class="field"><span>${esc(label)}</span>${
  rows?`<textarea rows="${rows}" data-bind="${path}" data-kind="area">${esc(get(path))}</textarea>`:
    `<input type="${type}" value="${esc(get(path))}" data-bind="${path}" data-kind="text" name="${path}">`}</label>`;
function edScript(){
  const p='c.blocks.dialogue.';
  const subtitle=`<span class="muted sm ellipsis" title="${esc(S.c.name)}">${esc(S.c.name)}</span>`;
  return edTitle(S.c.template==='agro'?'Диалог с поставщиком':'Сценарий разговора',subtitle)+
    edEntry(p+'role','Роль')+edEntry(p+'goal','Цель разговора','area',2)+edEntry(p+'script','Сценарий','area',6)+
    edDisclosure('Ветвления и возражения',
      pairsView(p+'branches','Ветки разговора','Условие','Что сказать')+
      pairsView(p+'objections','Возражения','Возражение','Ответ'),'branches');
}
function edSettings(){
  const p='c.blocks.dialogue.';
  const advanced=field('c.name','Название кампании')+
    field(p+'knowledge_base','Справка для этой кампании','area')+
    field(p+'collect','Вести диалог по полям карточки','check',[],S.c.template==='blank'?'disabled':'')+
    '<p class="tip">В этом режиме менеджер задаёт вопросы по порядку полей. Поиск по справочникам доступен по разрешённым инструментам чтения.</p>'+
    (S.c.template==='agro'?field(p+'source_id','Название источника цен в базе знаний','text',[],'required')+
      '<p class="tip">Укажите точное название коммерческого CSV. После сохранения базы и публикации кампании откройте проверку правил и подтвердите прайс.</p>':'');
  return edDisclosure('Настройки кампании',advanced,'settings');
}
function edKnowledgeRows(search=''){
  const q=search.trim().toLocaleLowerCase('ru-RU');
  return S.docs.map((doc,i)=>{
    const text=String(doc.content||''), name=String(doc.id||'');
    const line=text.split(/\r?\n/).find(s=>s.toLocaleLowerCase('ru-RU').includes(q));
    if(q&&!name.toLocaleLowerCase('ru-RU').includes(q)&&line===undefined)return '';
    return edRow(`<h3>${esc(name||'Без названия')}${doc.format?' · '+esc(doc.format.toUpperCase()):''}</h3>
      <div class="tip ellipsis">${esc((line||text).slice(0,120))}</div>`,edOpen('docs.'+i,'Открыть','doc'));
  }).join('')||`<p class="tip">${q?'Совпадений нет. Попробуйте другое слово.':'Добавьте первый источник или загрузите файл.'}</p>`;
}
function edKnowledge(){
  return edTitle('База знаний',edButton('ed-open','upload','Добавить','plus'))+
    '<p class="tip">Загрузите файл CSV, TXT, JSON или Markdown. В черновике поиск идёт по названиям и содержимому документов.</p>'+
    `<label class="search ed-search">${ic('search')}<input type="search" aria-label="Поиск по документам черновика" id="ed-search" placeholder="Найти в документах"></label>
    <div id="ed-hits">${edKnowledgeRows()}</div>`;
}
function optionalFields(){
  const allowed=new Map(allFields().filter(([key,f])=>key&&f.type!=='array<object>'&&f.ask_in_call&&
    !f.required_for_completion&&typeof f.question==='string'&&/^[^?]{3,239}\?$/u.test(f.question)&&
    !/[\p{C}\p{Z}]/u.test(f.question.replaceAll(' ','')))
    .map(([key,f])=>[key,f.question]));
  // Repeat the draft guard after any change to the columns or their order.
  for(const table of S.c.blocks.schema.fields){
    if(table.type!=='array<object>')continue;
    const columns=list(table.fields).filter(f=>f.ask_in_call);
    const label=columns.find(f=>f.type==='string');
    if(label&&columns.some(f=>f.required_for_completion))allowed.delete(table.key+'.'+label.key);
  }
  return allowed;
}
function optionalQuestions(){
  const rows=list(S.c.blocks.dialogue.optional_questions), allowed=optionalFields();
  return edDisclosure('Условные вопросы · '+rows.length,
    '<p class="tip">Условный вопрос исключается из начального плана. Его может предложить второй контур по словам собеседника. Для применения сохраните черновик и опубликуйте кампанию.</p>'+
    rows.map((q,i)=>edRow(`<strong>${esc(q.text)}</strong><p class="tip">${esc(q.path)} · ${esc(q.trigger_terms.join(', '))} · Приоритет ${esc(q.priority)}</p>`+
      (allowed.get(q.path)===q.text?'':'<p class="danger">Поле изменилось. Обновите или удалите условие.</p>'),
      edButton('optional-edit',i,'Изменить')+edButton('optional-remove',i,'Удалить'))).join('')+
    (rows.length<32?edButton('optional-edit','','Добавить условие','plus'):''),'optional-questions');
}
function editOptionalQuestion(id){
  const d=S.c.blocks.dialogue, rows=list(d.optional_questions), index=id===''?rows.length:Number(id);
  const current=rows[index], allowed=optionalFields();
  const choices=[...allowed].filter(([key])=>!rows.some((q,i)=>i!==index&&q.path===key))
    .map(([key,text])=>[key,key+' · '+text]);
  if(!choices.length)throw Error('Для свободного необязательного поля включите «Выяснить в разговоре» и задайте вопрос из 4–240 символов с одним вопросительным знаком в конце. Название позиции с обязательными колонками должно остаться в основном плане.');
  dialog('Условный вопрос',
    select('Поле и вопрос из карточки','path',[['','Выберите поле'],...choices],current?.path,'required')+
    input('Слова или фразы через запятую','terms',current?.trigger_terms.join(', '),'text','required')+
    input('Приоритет от 0 до 100','priority',current?.priority??50,'number','required min="0" max="100" step="1"'),
    'Применить',data=>{
      const path=data.get('path'), priority=Number(data.get('priority'));
      const trigger_terms=data.get('terms').split(',').map(s=>s.trim());
      if(index>=32||!choices.some(([key])=>key===path)||!Number.isInteger(priority)||priority<0||priority>100)
        throw Error('Проверьте выбранное поле и приоритет.');
      if(trigger_terms.length>12||trigger_terms.some(s=>!/^[\p{L}\p{N}_ -]{2,64}$/u.test(s)))
        throw Error('Введите от 1 до 12 фраз по 2–64 символа. Разрешены буквы, цифры, пробелы, дефис и подчёркивание.');
      rows[index]={path,text:allowed.get(path),priority,trigger_terms};
      d.optional_questions=rows;
      editView();
    });
}
function edSchema(){
  const path='c.blocks.schema.fields', fields=get(path);
  const fieldRow=(f,p)=>edRow(`<strong>${esc(f.label||f.key||'Без названия')}</strong><p class="tip">${esc(word(f.type))}${f.required_for_completion?' · Обязательно':''}${f.required_before_call?' · До звонка':''}</p>`,edOpen(p));
  const rows=fields.map((f,i)=>f.type!=='array<object>'?fieldRow(f,path+'.'+i):'').join('');
  return edTitle('Поля карточки',edButton('add-field',path,'Добавить поле','plus'))+
    `<div><h3>${S.c.template==='agro'?'Поставщик':'Контакт'} · 1:1</h3>
      <p class="tip">Одна запись на контакт.</p>${rows||'<p class="tip">Полей пока нет.</p>'}</div>`+
    fields.map((f,i)=>{
      if(f.type!=='array<object>')return '';
      const p=path+'.'+i;
      return `<div><div class="between ed-title"><h3>${esc(f.label||f.key||'Таблица позиций')} · 1:N</h3>${edOpen(p,'Настроить')}</div>
        <p class="tip">У каждой позиции свой item_id. Условия одной позиции не меняют соседние строки.</p>
        ${list(f.fields).map((child,j)=>fieldRow(child,p+'.fields.'+j)).join('')}
        <div class="ed-inset">${edButton('add-field',p+'.fields','Добавить колонку','plus')}</div></div>`;
    }).join('')+optionalQuestions();
}
function edFunnel(){
  const f=S.c.blocks.funnel, labels=new Map(allFields().map(([k,v])=>[k,v.label||k]));
  let n=0;
  const rows=['rules','triggers'].map(group=>list(f[group]).map((r,i)=>{
    const when=r.when||{},key=when.field, op=opNames[when.op]||word(when.op);
    const value=when.op==='eq'?(' · '+(typeof when.value==='boolean'?(when.value?'Да':'Нет'):String(when.value??''))):'';
    const target=group==='rules'?r.stage:word(r.next_action);
    return edRow(`<h3>${++n}. ${esc(labels.get(key)||key)} · ${esc(op)}${esc(value)}</h3>
      <p class="tip">${esc(target||'Не выбрано')}${r.rule_id?' · '+esc(r.rule_id):''}</p>`,edOpen('c.blocks.funnel.'+group+'.'+i));
  }).join('')).join('');
  return edTitle('Правила воронки',edButton('add-rule','rules','Добавить правило','plus'))+
    '<p class="tip">Условия проверяются в указанном порядке. Переходы между этапами и отложенные действия настраиваются отдельно.</p>'+
    `<div>${rows||'<p class="tip">Условия пока не заданы.</p>'}</div>
    <div class="actions">${edOpen('stages','Настроить этапы')}${edTest('btn small')}</div>`;
}
function edTools(){
  const tools=list(S.c.blocks.actions.tools);
  return edTitle('REST-инструменты',edButton('add-tool','','Добавить API','plus'))+
    '<p class="tip">Настройте чтение из справочника или запись во внешнюю систему. Указывайте только ссылку на секрет. Проверка настроек не отправляет запросов.</p>'+
    '<div>'+tools.map((t,i)=>{
      const knowledge=t.kind==='knowledge',stock=stockMode()&&S.c.stock_catalog_id&&t.id==='stock_read';
      const title=knowledge?'Чтение справочника':t.id||word(t.skill)||'Новый инструмент';
      const info=stock?'Локальный каталог · Только чтение':knowledge?t.lookup?.source_id||t.id:
        t.url?[t.method,t.url].filter(Boolean).join(' · '):'Адрес REST API не настроен';
      return edRow(`<h3>${esc(title)}</h3><div class="tip ellipsis">${esc(info)}</div>`,
        `<div class="actions">${edOpen('c.blocks.actions.tools.'+i,stock?'Подробнее':'Изменить')}${edButton('tab','simulate','Проверка','wave','btn small',S.c.published_version?'':'disabled')}</div>`);
    }).join('')+(tools.length?'':'<p class="tip">Нет подключённых инструментов.</p>')+'</div>';
}

// Extract the actual controls of one entry. Field type, lookup and permissions
// are resolved by the original renderers each time the selected record changes.
function edFragment(html){
  const t=document.createElement('template');t.innerHTML=html;return t.content;
}
function edMore(){
  if(S.tab==='dialogue')return edSettings();
  if(S.tab==='knowledge'){
    const original=edFragment(knowledgeView());
    return edDisclosure('Проверить поиск по справочникам',
      '<p class="tip">При сохранении обновляется весь список документов. Чтобы изменения вступили в силу, опубликуйте кампанию.</p>'+
      [...original.children].slice(1).map(x=>x.outerHTML).join(''),'search');
  }
  if(S.tab==='funnel'){
    const panels=edFragment(rulesView());
    return edDisclosure('Отложенные действия и маршруты отказа',
      edButton('add-rule','triggers','Добавить отложенное действие','plus')+(panels.lastElementChild?.outerHTML||''),'refusal');
  }
  if(S.tab==='tools')return '<div class="actions">'+edButton('add-knowledge-tool','','Подключить CSV','plus')+'</div>'+stockPanel();
  return '';
}
function edRail(){
  const c=S.c, test=!!c.published_version;
  const prior=list(c.previous_versions).map(v=>edButton('restore-draft',v,'Версия '+v)).join('')+
    (c.template==='agro'?edButton('restore-draft','agro-migration','Обновить старую схему Агро'):'');
  return `<aside class="rail"><section class="box pad">${edTitle(S.manager.name,edButton('manager',S.manager.id,'Профиль','user','txtbtn'))}
    ${wave()}<dl>${pair('Голос',esc(S.p.voice||'—'))+pair('Кампания',esc(c.name))+pair('Публикация',test?'Версия '+esc(c.published_version):'Ещё нет')}</dl>
    <div class="line"></div><h3>Проверка без звонков</h3>
    <p class="tip">${test?'Используется опубликованная версия '+esc(c.published_version)+'. Правки черновика не участвуют.':'Сначала опубликуйте сценарий. Звонков не будет.'}</p>
    <div class="ed-inset">${edTest()}</div></section>
    <div class="actions ed-shortcuts">${edButton('tree','','Кампании','cube','txtbtn')}<button type="button" class="txtbtn" data-act="page" data-id="1">Телефония и очередь ${ic('arrow')}</button></div>
    ${edDisclosure('Версии и перенос',`<p class="tip">Версия профиля · ${esc(c.manager_version)}. Версия справочников · ${esc(c.knowledge_version)}</p>
      <div class="actions">${edButton('reassign','','Сменить менеджера','user')}</div>`+
      (prior?`<p class="tip">Выбор версии создаст черновик с прежними настройками и справочниками. Текущие разговоры сохраняются. Для применения потребуется публикация.</p><div class="actions">${prior}</div>`:''),'versions')}
    </aside>`;
}
let edSheet=null,edPending=null;
const edSnapshot=()=>({campaign:S.c,tab:S.tab,dirty:S.dirty,
  saved:structuredClone({blocks:S.c.blocks,docs:S.docs,pairs:S.pairs})});
function edSelect(id,source,prior=edSnapshot()){
  edSheet={...prior,id,record:get(id),opener:source?.dataset?.act,openerId:source?.dataset?.id,
    filter:$('#ed-search')?.value||'',returnY:window.scrollY};
}
function edCurrent(){
  return !!(edSheet&&S.page===0&&edSheet.campaign===S.c&&edSheet.tab===S.tab);
}
function edEditRecord(id){
  if(id==='upload')return ['Добавить документ',
    '<p class="tip">Загрузите файл в UTF-8 размером до 3 МБ или создайте документ вручную. Сохраните изменения в черновике.</p>'+
    '<label class="field"><span>Файл TXT, Markdown, CSV или JSON</span><input type="file" id="file-doc" accept=".txt,.md,.csv,.json"></label>'+
    edButton('add-doc','','Ввести текст вручную','plus')];
  if(id==='stages')return ['Этапы воронки',edFragment(rulesView()).firstElementChild.outerHTML];
  if(!get(id)||get(id)!==edSheet.record)return null;
  let entry,heading;
  if(id.startsWith('docs.')){
    heading='Документ кампании';
    entry=edFragment(knowledgeView()).querySelectorAll('article.entry')[Number(id.split('.').at(-1))];
  }else if(id.startsWith('c.blocks.actions.tools.')){
    heading='Инструмент кампании';
    entry=edFragment(toolsView()).querySelectorAll('article.entry')[Number(id.split('.').at(-1))];
  }else{
    const schema=id.startsWith('c.blocks.schema.fields.');
    heading=schema?'Поле карточки':'Правило воронки';
    const nodes=edFragment(schema?schemaFields('c.blocks.schema.fields'):rulesView());
    entry=[...nodes.querySelectorAll('[data-bind]')].find(x=>x.dataset.bind===id+(schema?'.label':'.rule_id'))?.closest('article.entry');
  }
  return entry?[heading,entry.outerHTML]:null;
}
function edSheetView(){
  if(!edCurrent()){edSheet=null;return '';}
  const entry=edEditRecord(edSheet.id);
  if(!entry){edSheet=null;return '';}
  const [title,controls]=entry;
  return `<dialog id="ed-detail" class="side" aria-labelledby="ed-detail-title">
    <div class="modalhead between"><h2 id="ed-detail-title">${esc(title)}</h2>
      ${edButton('ed-cancel','','','x','iconbtn','aria-label="Закрыть"')}</div>
    <div class="body"><p id="ed-error" class="danger sm" role="alert"></p><div id="ed-form" class="stack">${controls}</div>
    <div class="modalfoot">${edButton('ed-cancel','','Отмена','','btn')}${edSheet.id==='upload'?'':edButton('ed-apply','','Применить','','btn main')}</div></div></dialog>`;
}
function editorPage(){
  const published=S.c.published_version;
  const status=S.tab==='knowledge'?'База знаний '+S.c.knowledge_version:'Черновик '+S.c.version;
  const views={dialogue:edScript,knowledge:edKnowledge,schema:edSchema,funnel:edFunnel,tools:edTools};
  const main=S.tab==='simulate'?
    `<div class="stack legacy">${simulateView()}</div>`:
    `<div class="split"><div class="ed-primary"><div class="box pad stack">${(views[S.tab]||edScript)()}</div>${edMore()}</div>${edRail()}</div>`;
  return `<div class="pagehead between"><div><h1>ИИ-менеджеры и кампании</h1></div>
    <div class="actions">${window.dualSettings?.entry()||''}${window.speedSettings?.entry()||''}${edButton('save','','Сохранить черновик','','btn',S.dirty?'':'disabled')}${edButton('publish','','Проверить изменения','','btn main')}</div></div>
    <section class="ed"><div class="between ed-nav"><div class="tabs">${editorTabs.map(([key,label])=>edButton('tab',key,label,'','',`aria-pressed="${S.tab===key}"`)).join('')}</div>
    <span class="muted sm" id="ed-status" role="status">${S.dirty?'Не сохранено':esc(S.tab==='simulate'?'Публикация '+(published||'—'):status)}</span></div>
    ${main}${edSheetView()}</section>`;
}
function editorTrackDirty(){
  const flag=$('#ed-status');
  if(flag&&S.dirty){
    flag.textContent='Не сохранено';
    const b=root.querySelector('[data-act=save]');
    if(b)b.disabled=false;
  }
}
function edFinish(discard){
  if(!edCurrent())return;
  const old=edSheet;
  edSheet=null;
  if(discard&&old.id!=='upload'){
    Object.assign(S.c,{blocks:old.saved.blocks});
    Object.assign(S,{docs:old.saved.docs,pairs:old.saved.pairs,dirty:old.dirty});
  }
  $('#ed-detail')?.close();render();
  if(old.filter&&$('#ed-search')){
    $('#ed-search').value=old.filter;$('#ed-hits').innerHTML=edKnowledgeRows(old.filter);
  }
  window.scrollTo(0,old.returnY);
  const target=[...root.querySelectorAll('button[data-act]')].find(b=>b.dataset.act===old.opener&&b.dataset.id===old.openerId);
  (target||root.querySelector('[aria-pressed=true]'))?.focus({preventScroll:true});
}
async function editorAction(act,id,b){
  if(S.page!==0||!S.c)return;
  if(act==='ed-open'){
    b||=[...root.querySelectorAll('button[data-act=ed-open]')].find(x=>x.dataset.id===id);
    edSelect(id,b);render();return;
  }
  if(act==='ed-cancel'){edFinish(true);return;}
  if(act==='ed-apply'){
    const invalid=$('#ed-detail')?.querySelector('[data-bind]:invalid,[data-pair]:invalid');
    if(invalid){invalid.reportValidity();return;}
    edFinish(false);
  }
}
function editorBeforeEdit(path){
  if(S.page!==0||!S.c)return;
  if(!path&&edCurrent()&&edSheet.id==='upload'&&S.docs.length>edSheet.saved.docs.length)
    path='docs.'+(S.docs.length-1)+'.id';
  if(path&&(!edCurrent()||edSheet.id==='upload')){
    const prior=edPending?.campaign===S.c?edPending:edCurrent()?edSheet:null;
    const id=path.slice(0,path.lastIndexOf('.'));
    if(prior){
      const source=prior.source?.dataset.act==='add-doc'||prior.id==='upload'?root.querySelector('[data-act=ed-open][data-id=upload]'):prior.source;
      edSelect(id,source,prior);
    }else if(id.startsWith('docs.')){
      const snap=edSnapshot();
      snap.saved.docs.pop();
      edSelect(id,null,snap);
    }
  }
  edPending=null;
}
function editorAfterRender(){
  const q=$('#ed-search');
  if(q)q.addEventListener('input',()=>{$('#ed-hits').innerHTML=edKnowledgeRows(q.value);});
  const sheet=$('#ed-detail');
  if(sheet&&edCurrent()){
    sheet.addEventListener('cancel',e=>{e.preventDefault();edFinish(true);});
    sheet.showModal();
  }
  for(const node of root.querySelectorAll('[data-ed-details]')){
    const current=S.c;
    node.open=edSections.get(current)?.has(node.dataset.edDetails)||false;
    node.addEventListener('toggle',()=>{
      if(!node.isConnected)return;
      if(!edSections.has(current))edSections.set(current,new Set());
      const shown=edSections.get(current);
      if(node.open)shown.add(node.dataset.edDetails);else shown.delete(node.dataset.edDetails);
    });
  }
}
const edSections=new WeakMap();
document.addEventListener('click',e=>{
  if(S.page!==0||!S.c||busy)return;
  const b=e.target.closest('.ed button[data-act]');
  if(!b)return;
  if(['add-field','add-rule','add-doc','add-tool','add-knowledge-tool'].includes(b.dataset.act)&&(!edCurrent()||edSheet.id==='upload')){
    edPending={...edSnapshot(),source:b};
    setTimeout(()=>{if(edPending?.source===b)edPending=null;},0);
  }
},true);
root.addEventListener('invalid',e=>{
  if(S.page!==0)return;
  for(let n=e.target.closest('details');n;n=n.parentElement.closest('details'))n.open=true;
},true);



// Telephony is a view of the existing campaign, queue and command contracts.
// A local filter never changes the contact ids sent to the dispatcher.
const qBtn=(act,title,glyph='',css='btn',id='',attrs='')=>
  btn(act,title,glyph,css,`data-id="${esc(id)}" ${attrs}`);
const qField=(label,content,cls='')=>`<label class="field ${cls}"><span>${esc(label)}</span>${content}</label>`;
const qInput=(label,name,value='',type='text',attrs='')=>qField(label,`<input type="${type}" name="${esc(name)}" value="${esc(value)}" ${attrs}>`);
const qSelect=(label,name,choices,value,attrs='')=>qField(label,`<select name="${esc(name)}" ${attrs}>${opts(choices,value)}</select>`);
const qContacts=()=>list(S.queue?.contacts);
const qSelected=()=>qContacts().filter(c=>!c.blocked&&S.checked.has(c.contact_id));
const qNoDial=()=>S.tree.studio?.dial===true?'Внешний набор доступен':'Внешний набор выключен';
const qLabels=new Map([
  ['review_no_questions','Цель уже достигнута · требуется проверка'],['plan_expired','Срок плана истёк'],
  ['plan_card_changed','Изменилась карточка'],['plan_publication_changed','Изменилась публикация'],
  ['plan_revoked','Разрешение на планирование отозвано'],['invalid_card','Проверьте карточку'],
  ['plan_version','План устарел'],['plan_invalid','План не прошёл проверку'],
  ['run_start','Начало запуска'],['run_end','Окончание запуска'],['due_at','Срок задания'],
  ['busy_minutes','Повтор при занятости'],['no_answer_minutes','Повтор при недозвоне'],
  ['recheck_pending','Повторная проверка'],['agreement_mismatch','Нужно уточнить договорённость'],
  ['agreement_deadline','Срок договорённости'],['window_end','Конец рабочего окна'],
  ['promised_at','Обещанный звонок'],['promised_at outside window','Обещанное время за пределами рабочего окна'],
  ['released_at','Освобождение номера'],['hold_until','Окончание блокировки'],['ended_at','Конец звонка'],
  ['cross_campaign_ended_at','Звонок другой кампании'],['lateness_minutes','Допуск опоздания'],
  ['forbidden','Запрет звонка'],['timezone','Часовой пояс'],['finished','Завершено'],
  ['dialog_plan','План разговора'],['conflict_at','Конфликт расписания']
]);
const qWord=value=>String(value).endsWith(':individual_required')?
  'Не получен обязательный индивидуальный план':qLabels.get(value)??word(value);
function queuePage(){
  const view=S.tab==='limits'?'delivery':S.tab;
  const actions=view==='contacts'?qBtn('q-import','Импорт CSV','plus','btn main'):view==='delivery'?''
    :qBtn('q-import','Импорт CSV','doc')+qBtn('q-contacts','Новый запуск','plus','btn main');
  const nav=[['queue','Очередь'],['contacts','Контакты'],['delivery','Телефония']];
  const body=S.tab==='limits'?qLimits():view==='delivery'?qDelivery():view==='contacts'?qContactPane():qJobPane();
  return `<div class="pagehead between"><div><h1>Телефония и очередь</h1></div><div class="actions">${actions}</div></div>
    <div class="q-main"><div class="tabs">${nav.map(([key,title])=>qBtn('tab',title,'','',key,
      'aria-pressed="'+(key===view)+'"')).join('')}</div>${body}</div>`;
}
function qPersonFor(job){
  return qContacts().find(c=>c.contact_id===job.contact_id);
}
function qStampDate(value){
  if(!value)return '—';
  try{
    return new Intl.DateTimeFormat('ru-RU',{timeZone:zone(),day:'numeric',month:'long',hour:'2-digit',
      minute:'2-digit'}).format(new Date(value));
  }catch{return date(value);}
}
function qJobPane(){
  const q=S.queue,jobs=list(q.jobs),runs=list(q.runs),pauses=list(q.pauses);
  const whose=S.tree.managers.find(m=>m.id===q.manager_id);
  const refresh=qBtn('refresh','Обновить','retry','txtbtn');
  if(!q.run_id)return empty('Нет заданий','Выберите контакты или добавьте их из CSV, чтобы запланировать запуск.',
    qBtn('q-contacts','К контактам','user')+refresh,'clock');
  const index=runs.findIndex(r=>r.run_id===q.run_id);
  const choice=runs.map((r,i)=>[r.run_id,'Запуск №'+(runs.length-i)+' · '+qWord(r.state)+' · '+r.run_id]);
  const paused=pauses.length>0||q.state==='paused';
  const lines=jobs.map((j,i)=>{
    const contact=qPersonFor(j);
    const reason=qWord(j.reason||j.basis||'—');
    const due=j.dial_not_before?qStampDate(j.dial_not_before):j.state==='waiting'?'Нужна сверка':'—';
    const name=contact?.enterprise||contact?.phone||j.contact_id;
    return `<tr data-open="q-job" data-q-index="${i}"><td>${qBtn('q-job',stamp(i%8)+esc(name),'','company',i)}</td>
      <td class="extra">${esc(reason)}</td>
      <td class="info"><span class="time" title="${esc(date(j.dial_not_before))}">${esc(due)}</span><span class="mobile">${esc(reason)}</span></td>
      <td><span class="state">${ic('clock',paused?'sub':'accent')}${esc(word(j.state))}</span></td>
      <td><div class="cellact"><span class="desktop">Подробнее</span>${ic('right','arrow')}</div></td></tr>`;
  }).join('');
  const queue=jobs.length?`<div class="box table"><table><thead><tr><th>Предприятие</th><th class="extra">Причина</th>
    <th class="info">Набор не ранее</th><th>Статус</th><th></th></tr></thead><tbody>${lines}</tbody></table></div>`
    :empty('В очереди нет заданий','Выберите другой запуск или откройте журнал звонков.',qBtn('page','Журнал звонков','doc','btn',3));
  return `<div class="q-head between"><div class="actions"><label class="q-selector" title="${esc(q.run_id)}">
      ${ic('clock')}<b>Запуск №${runs.length-index}</b>${ic('down')}<select id="run-picker" name="run" aria-label="Сменить запуск">${opts(choice,q.run_id)}</select></label>
      <span class="sm muted">${jobs.length} заданий · ${esc(qWord(q.state))}</span></div>
      <div class="actions">${paused?qBtn('resume','Возобновить','retry'):qBtn('pause','Приостановить','clock')}</div></div>
    ${pauses.length?`<div class="note q-pauses">Приостановлено · ${pauses.map(p=>esc(word(p))).join(', ')}</div>`:''}
    ${queue}<div class="q-meta between"><span>${esc(whose?.name||q.manager_id||'—')} · ${esc(zone())}</span>
      <span class="state">${ic('off')}${esc(qNoDial())}</span></div>
    ${promisePanel(q)}
    <div class="q-meta between"><span>Контакты · ${qContacts().length} &nbsp; Задания · ${jobs.length} &nbsp; Обещания под риском · ${esc(q.at_risk??'—')}</span>
      <div class="actions">${paused?qBtn('pause','Приостановить в другой области','','txtbtn'):''}${refresh}</div></div>`;
}
function qJobInfo(id) {
  const q=S.queue,job=q.jobs[id];
  if(!job)throw Error('Задание недоступно. Обновите очередь.');
  const c=qPersonFor(job), cancel=cancellation(job), slot=list(q.promises).find(p=>p.job_id===job.job_id);
  const values=[
    ['Телефон',c?.phone],['Статус',word(job.state)],['Состояние линии',word(job.line_status||'Нет попытки')],
    ['Причина',qWord(job.reason||job.basis)],['Основание',qWord(job.basis)],['Ограничение',qWord(job.limiter)],['Срок задания',date(job.due_at)],
    ['Последняя проверка',date(job.checked_at)],['Следующая проверка',date(job.next_check_at)],
    ['Набор не ранее',job.dial_not_before?date(job.dial_not_before):job.state==='waiting'?'Срок неизвестен · нужна сверка':'—'],
    ['Следующее действие',word(job.next_action)],
    ...(slot?[['Обещанный звонок',date(slot.due_at)],['Крайний срок',date(slot.deadline)],
      ['Защита мощности',slot.protected?'Защищена':'Не зарезервирована'],['Риск',slot.at_risk?'Под риском':'Не выявлен']]:[])];
  dialog(c?.enterprise||c?.phone||'Задание',
    `<dl>${values.map(([k,v])=>pair(k,esc(v??'—'))).join('')}</dl>
    <details class="q-details"><summary>Журнал решений и допуск</summary>${details(job.admissions)}</details>
    <div class="q-space actions">${qBtn('q-history','Разобрать','doc','btn',id)}
    ${cancel?qBtn('q-cancel-slot',cancel==='cancel_slot'?'Отменить слот':'Отменить задание','','btn danger',id):''}</div>`,'',null,'side');
}
function qVisible(){
  const term=($('#q-find')?.value||'').trim().toLocaleLowerCase('ru-RU');
  return qContacts().filter(c=>[c.enterprise,c.phone].join(' ').toLocaleLowerCase('ru-RU').includes(term));
}
function qContactRows(){
  const rows=qVisible(), enabled=rows.filter(c=>!c.blocked), filtered=!!$('#q-find')?.value.trim();
  if(!rows.length)return empty('Контакты не найдены','Проверьте название или номер телефона.',qBtn('q-clear','Очистить поиск'));
  const all=enabled.every(c=>S.checked.has(c.contact_id));
  const indices=new Map(qContacts().map((c,i)=>[c.contact_id,i]));
  return `<div class="box rowlist">
    <label class="sm muted"><input type="checkbox" id="${filtered?'q-all-filter':'check-all'}" ${!enabled.length?'disabled':all?'checked':''}>
      Выбрать доступные${filtered?' из найденных':''} · ${enabled.length}</label>
    ${rows.map(c=>{
      const idx=indices.get(c.contact_id), label=c.enterprise||'Без названия';
      const reason=c.active_run_id?qBtn('active-run','В работе','','q-link',c.active_run_id,'title="Открыть активный запуск"'):c.blocked?'Запрет звонка':'';
      return `<div class="contact q-contact-row"><input id="q-person-${idx}" aria-label="Выбрать ${esc(c.phone)}" type="checkbox" data-contact="${esc(c.contact_id)}"
        ${c.blocked?'disabled':S.checked.has(c.contact_id)?'checked':''}>
        <label for="q-person-${idx}" class="company grow flex">${stamp(idx%8)}<span>${esc(label)}<span class="q-tel time">${esc(c.phone)}</span></span></label>
        ${reason?`<span class="muted xs">${reason}</span>`:''}
        ${qBtn('q-person',ic('right'),'','q-person-info',idx,'aria-label="Сведения о контакте '+esc(label)+'"')}</div>`;
    }).join('')}</div>`;
}
function qSummary(){
  const selected=qSelected(), total=qContacts().length, published=S.c.published_version, cfg=S.c.blocks.delivery;
  const m=S.tree.managers.find(v=>v.id===S.c.published_manager_id);
  const who=published?(m?.name||S.c.published_manager_id||'—'):S.manager.name;
  const act=published?qBtn('q-start','Настроить запуск '+ic('arrow'),'','btn main wide','',selected.length?'':'disabled')
    :qBtn('page','К публикации','','btn main wide',0);
  return `<section class="box pad q-card"><h2>Новый запуск</h2><dl>${pair('Выбрано',selected.length+' из '+total)}
    ${pair('Менеджер',esc(who))}${pair('Версия',published?'Публикация '+esc(published):'Не опубликовано')}
    ${pair('Номер в настройках',esc(cfg.did||'—'))}
    ${pair('Рабочее окно',esc(cfg.window_start)+' – '+esc(cfg.window_end)+'<br>'+esc(cfg.timezone))}</dl>
    <p class="tip">${!published?'Для запуска опубликуйте сценарий.':selected.length?'Запуск использует опубликованные настройки.':'Выберите хотя бы один доступный контакт.'}</p>${act}</section>
    <div class="mobile mobi-summary"><div class="sm"><b>Выбрано ${selected.length}</b><p class="xs">${published?'из '+total:'Не опубликовано'}</p></div>${act}</div>`;
}
function qContactPane(){
  const contacts=qContacts();
  if(!contacts.length)return empty('Контактов пока нет','Загрузите файл или вставьте таблицу.',qBtn('q-import','Добавить контакты','plus'),'user');
  return `${browserPhonePanel()}<div class="split q-grid"><div class="q-list"><div class="between q-head"><h2>Контакты <span class="count">${contacts.length}</span></h2>
    <label class="search">${ic('search')}<input type="search" id="q-find" placeholder="Поиск по базе" aria-label="Поиск контактов"></label></div>
    <div id="q-list"></div></div><div id="q-summary"></div></div>`;
}
function qSelectionChanged(){
  const shown=qVisible().filter(c=>!c.blocked), checked=shown.filter(c=>S.checked.has(c.contact_id)).length;
  const all=$('#q-all-filter')||$('#check-all');
  if(all){all.indeterminate=checked>0&&checked<shown.length;all.checked=shown.length>0&&shown.length===checked;}
  const summary=$('#q-summary');
  if(summary)summary.innerHTML=qSummary();
  browserPhoneView?.selection();
}
function queueAfterRender(){
  if(S.page!==1||!S.c)return;
  const input=$('#q-find'), rows=$('#q-list');
  if(input&&rows){
    const show=()=>{rows.innerHTML=qContactRows();qSelectionChanged();};
    input.oninput=show;
    rows.onchange=e=>{
      if(e.target.id==='q-all-filter'||e.target.id==='check-all'){
        for(const c of qVisible())if(!c.blocked){
          if(e.target.checked)S.checked.add(c.contact_id);else S.checked.delete(c.contact_id);
        }
        for(const item of rows.querySelectorAll('[data-contact]:enabled'))item.checked=e.target.checked;
      }
      // Individual selections were already applied by changeData on input.
      qSelectionChanged();
    };
    show();
    attachBrowserPhone();
  }
  for(const row of root.querySelectorAll('tr[data-q-index]')){
    row.onclick=e=>{
      if(e.target.closest('button'))return;
      e.stopPropagation();
      row.querySelector('button').click();
    };
  }
}

function qDelivery(){
  const cfg=S.c.blocks.delivery, path='c.blocks.delivery.';
  const bind=(key,type)=>`data-bind="${path+key}" data-kind="${type}" required`;
  const number=(key,label)=>qInput(label,path+key,cfg[key],'number',bind(key,'number')+' min="1" step="1"');
  const time=(key,label)=>qInput(label,path+key,cfg[key],'time',bind(key,'time'));
  const choices=(key,label,prompt,values)=>qSelect(label,path+key,
    [['',prompt],...values.map(v=>[v,v])],cfg[key],bind(key,'select'));
  const weekdays=['Пн','Вт','Ср','Чт','Пт','Сб','Вс'];
  const dialogue=!!S.tree.studio?.llm;
  const help=!S.c.published_version?'Опубликуйте кампанию, чтобы проверить её правила.':dialogue?
    'Проверьте диалог по сценарию кампании и посмотрите, какие данные попадают в карточку.':
    'Модель диалога не подключена. Доступна проверка правил на полях карточки.';
  return `<div class="split q-grid"><section class="box pad stack"><h2>Параметры обзвона</h2>
    <div id="q-config" class="formgrid">
      ${choices('line_id','Профиль ОАТС','Выберите линию',S.tree.lines)}
      ${choices('did','Исходящий номер','Выберите номер',S.p.dids.filter(x=>S.tree.dids.includes(x)))}
      <div class="span">${qInput('Часовой пояс кампании',path+'timezone',cfg.timezone,'text',bind('timezone','text'))}</div>
      ${time('window_start','Звонить с')}${time('window_end','До')}
      ${number('limit','Одновременных звонков')}${number('attempt_limit','Максимум попыток')}
      ${number('busy_minutes','Если занято, повтор через (мин)')}${number('no_answer_minutes','Нет ответа, повтор через (мин)')}
    </div><p class="tip">Изменения вступят в силу после публикации. Часовой пояс контакта имеет приоритет.</p>
    <div class="actions">${qBtn('save','Сохранить параметры','','btn main')}${qBtn('publish','Опубликовать')}
      <span id="dirty" class="dirty" ${S.dirty?'':'hidden'}>Не сохранено</span></div>
    <details class="q-details"><summary>Дни недели, вечер и приоритет</summary>
      <div class="actions q-space">${weekdays.map((day,i)=>`<label class="flex">
        <input type="checkbox" data-array="${path}days" value="${i+1}" ${cfg.days.includes(i+1)?'checked':''}> ${day}</label>`).join('')}</div>
      <div class="formgrid q-space">${time('evening_start','Начало вечера')}${number('weight','Вес в очереди')}</div>
    </details></section>
    <aside class="box pad stack"><h2>Тестовый канал</h2><p class="state sm">${ic('off')}${esc(qNoDial())}</p>
      <p>${help}</p>
      <div>${S.tree.studio?.campaign_test&&S.c.published_version?`<a class="btn" href="/campaign-test?campaign=${enc(S.c.id)}" target="_blank" rel="noopener">${icon('wave')} Проверить разговор</a>`:qBtn('q-test',dialogue?'Проверить разговор':'Проверить правила','wave','btn','',S.c.published_version?'':'disabled')}</div>
      <p class="tip">Проверка использует опубликованную версию кампании и не создаёт звонков.</p>
      <div>${qBtn('tab','Лимиты и время','clock','btn','limits')}</div>
    </aside></div>`;
}
function qLimits(){
  const q=S.queue;
  return `<div class="stack"><div class="between"><h2>Лимиты и время</h2><div class="actions">
    ${qBtn('refresh','Обновить','retry')}${qBtn('tab','К параметрам','','btn','delivery')}</div></div>
    ${panel('Загрузка ресурсов',q.resources.length?table(['Ресурс','Занято','Защищено','Предел','Версия',''],q.resources.map((r,i)=>
      [esc(word(r.kind||r.resource_key)),esc(r.used),esc(r.protected??'—'),esc(r.limit??'Не задан'),esc(r.version),
        qBtn('limit','Изменить','','btn',i)])):empty('Ресурсы не назначены'))}
    ${panel('Общие интервалы',`<form id="timing" class="stack"><div class="formgrid">${schedule.map(([k,l])=>
      qInput(l,k,q.time.values[k],'number',`required min="${['pause_minutes','cross_campaign_minutes'].includes(k)?0:1}" step="1"`)).join('')}</div>
      <p id="heartbeat" class="tip" ${q.time.values.stale_seconds>10?'hidden':''}>Проверка не реже, чем раз в 10 секунд, может вызвать лишние сверки активности.</p>
      <div><button class="btn main" type="submit">Сохранить интервалы</button></div></form>`,
      'Действуют для всех кампаний этого владельца. Изменения не создают звонков.')}</div>`;
}
function qPersonInfo(id){
  const c=qContacts()[id];
  if(!c)throw Error('Контакт недоступен. Обновите список.');
  dialog(c.enterprise||'Сведения о контакте',`<div class="stack">
    <dl>${pair('Телефон',esc(c.phone))}${pair('Часовой пояс',esc(c.timezone||'По кампании'))}
    ${pair('Ограничение',c.active_run_id?'В работе':c.blocked?'Запрет звонка':'—')}</dl>
    ${c.fields&&Object.keys(c.fields).length?details(c.fields):''}
    <div class="actions">${c.active_run_id?qBtn('q-active','Открыть активный запуск','clock','btn',c.active_run_id):''}
    ${qBtn('q-conversations','Журнал звонков','doc','btn',c.contact_id)}</div></div>`,'',null,'side');
}


// Read only the header to suggest a mapping. The server validates every row,
// assigns duplicate/error status and issues the id required for confirmation.
function qColumns(text,source){
  const delimiter=source==='paste'?'\t':',',columns=[];
  let quoted=false,current='';
  for(let i=text.charCodeAt(0)===0xfeff?1:0;i<text.length;i++){
    const c=text[i];
    if(c==='"'){
      if(quoted&&text[i+1]==='"'){current+='"';i++;}else quoted=!quoted;
    }else if(!quoted&&(c==='\n'||c==='\r'))break;
    else if(!quoted&&c===delimiter){columns.push(current);current='';}
    else current+=c;
  }
  columns.push(current);
  return columns.filter(c=>c.trim());
}
function qBack(title,fn){
  const back=$('#modal-form footer [data-act="close"]')||$('#modal-form .modalfoot [data-act="close"]');
  if(!back)return;
  back.textContent=title;
  back.onclick=e=>{e.preventDefault();e.stopPropagation();task(fn);};
}
function qImportBox(){
  const initial=S.importDraft||{};
  const extras=(S.c.published_version?S.c.published_fields:S.c.blocks.schema.fields)
    .filter(f=>!['phone','enterprise','timezone'].includes(f.key)&&f.type!=='array<object>');
  dialog('Импорт контактов',`<div class="stack">
    ${qField('Файл CSV или TSV · UTF-8','<input type="file" id="contact-file" accept=".csv,.tsv,.txt">')}
    <div class="between"><h3>Или вставьте таблицу</h3></div>
    <label class="field"><textarea aria-label="Контакты" name="text" rows="7" id="q-raw" required placeholder="Предприятие,Телефон">${esc(initial.text)}</textarea></label>
    <p class="tip">Первая строка — заголовки. Используйте запятые в CSV и табуляцию во вставленной таблице. Проверим номера и покажем дубли перед импортом.</p>
    <details class="q-details"><summary>Формат и названия колонок</summary>
      <div class="formgrid q-space">
        ${qSelect('Источник','source',[['csv','CSV'],['paste','Вставка таблицы']],initial.source||'csv')}
        ${qInput('Телефон','phone',initial.phone,'text','placeholder="Автоматически"')}
        ${qInput('Предприятие','enterprise',initial.enterprise,'text','placeholder="Автоматически"')}
        ${qInput('Часовой пояс','timezone',initial.timezone,'text','placeholder="Автоматически"')}
        ${extras.map((f,i)=>qInput((f.label||f.key)+(f.required_before_call?' · обязательно':''),'x'+i,initial['x'+i])).join('')}
      </div>
    </details></div>`,'Проверить строки',async data=>{
      const values=S.importDraft=Object.fromEntries(data);
      const columns=qColumns(values.text,values.source);
      if(!columns.length)throw Error('Проверьте заголовки таблицы и разделители.');
      const match=(name,pattern)=>values[name]||columns.find(h=>pattern.test(h.trim()))||'';
      const phone=match('phone',/^(телефон|тел\.?|номер|номер телефона|phone|mobile|phone_e164)$/i);
      const enterprise=match('enterprise',/^(предприятие|название|компания|организация|enterprise|name|company)$/i);
      const timezone=match('timezone',/^(часовой пояс|timezone|time_zone)$/i);
      const fields=[['phone',phone],['enterprise',enterprise],['timezone',timezone],
        ...extras.map((f,i)=>[f.key,values['x'+i]])];
      const mapping=Object.fromEntries(fields.filter(([,v])=>v?.trim()));
      if(!phone){qImportReview(values,columns,mapping);return false;}
      await qCheckRows(values,columns,mapping);
      return false;
    },'side');
  $('#q-raw').oninput=e=>{
    const first=e.target.value.split(/\r?\n/,1)[0];
    if(first.includes('\t'))e.target.form.elements.source.value='paste';
    else if(first.includes(','))e.target.form.elements.source.value='csv';
  };
}
async function qCheckRows(values,columns,mapping){
  const form=$('#modal-form');
  const preview=await api(campaign('/import/preview'),'POST',{source:values.source,text:values.text,mapping});
  if(modal.open&&form===$('#modal-form'))qImportReview(values,columns,mapping,preview);
}
function qImportReview(values,columns,mapping,preview){
  const choices=columns.map(c=>[c,c]);
  const rows=list(preview?.rows).map(r=>{
    const errors=Object.keys(r.errors||{}),extra=Object.keys(r.fields||{}).length;
    const label=r.status==='accepted'?'Добавим':r.status==='duplicate'?'Дубль':errors.includes('phone')?'Проверьте номер':'Ошибка';
    const status=`<span class="sm ${r.status==='accepted'?'accent':'muted'}">${label}</span>`;
    return `<div class="q-receipt"><div class="grow">${esc(r.row_number)}. ${esc(r.enterprise||'Без названия')}
      <div class="time">${esc(r.phone||'—')}</div></div>
      ${errors.length||extra?`<details class="q-issues"><summary title="${errors.length?'Показать замечания':'Показать поля карточки'}">${status}</summary>
        ${errors.length?details(r.errors):''}${extra?details(r.fields):''}</details>`:status}</div>`;
  }).join('');
  dialog('Проверка контактов',`<div class="stack"><div class="formgrid">
    ${qSelect('Предприятие','enterprise',[['','Не указано'],...choices],mapping.enterprise||'')}
    ${qSelect('Телефон','phone',[['','Выберите столбец'],...choices],mapping.phone||'','required')}</div>
    <div id="q-receipt" aria-live="polite">${preview?`<h3>Добавим ${esc(preview.accepted)} · Дубли ${esc(preview.duplicates)} · Ошибки ${esc(preview.errors)}</h3>
      <div class="q-space">${rows||'Нет строк для импорта'}</div>`:'Укажите столбец с телефоном.'}</div>
    <p id="q-map-note" class="tip" hidden>Сопоставление изменилось. Проверьте строки ещё раз.</p></div>`,
    preview?'Подтвердить импорт':'Проверить строки',async data=>{
      const phone=data.get('phone'),enterprise=data.get('enterprise');
      if(!preview||phone!==mapping.phone||enterprise!==(mapping.enterprise||'')){
        const updated={...mapping,phone,enterprise};
        if(!enterprise)delete updated.enterprise;
        Object.assign(values,{phone,enterprise});
        await qCheckRows(values,columns,updated);
        return false;
      }
      if(!preview.accepted)throw Error('Нет подходящих строк для импорта.');
      const receipt=await api(campaign('/import'),'POST',{import_id:preview.import_id});
      S.importDraft=null;S.tab='contacts';S.checked=new Set(list(receipt.contact_ids));
      await loadQueue();render();flash('Импорт подтверждён');
    },'side');
  qBack('Исправить',qImportBox);
  const form=$('#modal-form'),submit=form.querySelector('button[type="submit"]');
  const sync=()=>{
    const changed=form.elements.phone.value!==(mapping.phone||'')||form.elements.enterprise.value!==(mapping.enterprise||'');
    $('#q-map-note').hidden=!changed;
    $('#q-receipt').hidden=changed;
    submit.disabled=!changed&&!!preview&&!preview.accepted;
    submit.textContent=changed||!preview?'Проверить строки':'Подтвердить импорт';
  };
  form.onchange=sync;
  sync();
}


function qStartDialog(previous={}){
  const selected=qSelected(),version=S.c.published_version;
  if(!selected.length)throw Error('Выберите хотя бы один доступный контакт.');
  if(!version)throw Error('Сначала опубликуйте кампанию.');
  const browserZone=Intl.DateTimeFormat().resolvedOptions().timeZone;
  const manager=S.tree.managers.find(m=>m.id===S.c.published_manager_id);
  const local=value=>esc(new Date(value).toLocaleString('ru-RU',{dateStyle:'medium',timeStyle:'short'}));
  dialog('Настроить запуск',`<div class="stack"><p>${esc(S.c.name)} · Выбрано контактов — ${selected.length}</p>
    ${qInput('Начало','start',previous.start,'datetime-local','id="q-begin"')}
    ${qInput('Завершение','end',previous.end,'datetime-local','id="q-end"')}
    <p class="tip">Время браузера · ${esc(browserZone)}. Если оставить поля пустыми, запуск начнётся сразу и будет без даты окончания.</p>
    <p class="tip">Для звонков используется рабочее окно опубликованной кампании. За его пределами задания ожидают доступного времени.</p>
    </div>`,'Проверить запуск',data=>{
      const start=data.get('start'),end=data.get('end');
      if((start&&+new Date(start)<Date.now()-60000)||(end&&+new Date(end)<=(start?+new Date(start):Date.now())))
        throw Error('Начало должно быть в будущем, завершение — позже начала.');
      const body={command_id:uuid(),contact_ids:selected.map(r=>r.contact_id)};
      if(start)body.starts_at=new Date(start).toISOString();
      if(end)body.ends_at=new Date(end).toISOString();
      dialog('Проверьте запуск',`<dl>${pair('Кампания',esc(S.c.name))}
        ${pair('Менеджер',esc(manager?.name||S.c.published_manager_id||'—'))}${pair('Публикация',esc(version))}
        ${pair('Начало',start?local(start):'Сразу')}${pair('Завершение',end?local(end):'Без срока')}
        ${pair('Зона браузера',esc(browserZone))}${pair('Получатели · '+selected.length,selected.map(c=>esc(c.enterprise||c.phone)).join(', '))}</dl>
        <div class="note q-space">Задания появятся в очереди. ${esc(qNoDial())}.</div>`,
        'Создать запуск',()=>{
          const ids=qSelected().map(c=>c.contact_id);
          if(version!==S.c.published_version||ids.length!==body.contact_ids.length||ids.some((v,i)=>v!==body.contact_ids[i]))
            throw Error('Изменились версия или выбор контактов. Откройте настройки запуска заново.');
          return command('start',body);
        });
      qBack('Назад',()=>qStartDialog({start,end}));
      return false;
    });
}
async function queueAction(act,id,b){
  if(!S.c)return false;
  switch(act){
    case 'q-contacts':
      if(S.page===1)return goTab('contacts');
      if(!canLeave())return;
      if(S.dirty)return reload(S.manager.id,S.c.id,1,'contacts');
      return navigate(()=>Object.assign(S,{page:1,tab:'contacts',selected:[],contact:null,job:null}));
    case 'q-test':
      if(S.c.published_version&&canLeave())return reload(S.manager.id,S.c.id,0,'simulate');
      return;
    case 'q-job':return qJobInfo(id);
    case 'q-cancel-slot':return handle('cancel-slot',id,b);
    case 'q-history':modal.close();return handle('job',id,b);
    case 'q-active':modal.close();return handle('active-run',id,b);
    case 'q-conversations':return handle('contact-history',id,b);
    case 'q-person':return qPersonInfo(id);
    case 'q-clear':{
      const input=$('#q-find');
      input.value='';input.dispatchEvent(new Event('input',{bubbles:true}));input.focus();return;
    }
    case 'q-import':return qImportBox();
    case 'q-browser-call':return browserPhoneView?.confirmCall();
    case 'q-start':return qStartDialog();
    default:return false;
  }
}



const uxBtn=(act,key,t,i='',css='btn',attrs='')=>btn(act,t,i,css,`data-id="${esc(key)}" ${attrs}`);
const uxTabs=(arr,current,act)=>`<div class="tabs">${arr.map(([k,t])=>uxBtn(act,k,t,'','',`aria-pressed="${current===k}"`)).join('')}</div>`;
function uxTable(headers,rows){
 return `<div class="box table ux-table"><table><thead><tr>${headers.map(([t,c])=>`<th class="${c||''}">${t}</th>`).join('')}</tr></thead><tbody>${rows.map(cols=>`<tr data-open="row">${cols.map((v,i)=>`<td class="${headers[i]?.[1]||''}">${v}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
document.addEventListener('click',e=>{
 const tr=e.target.closest('.ux-table tr[data-open]');
 if(!tr||e.target.closest('button,a,input,select,summary')||window.getSelection()?.toString())return;
 tr.querySelector('button')?.click();
});
function uxCompany(r,act='attempt',id=r.attempt_id){
 const name=r.enterprise||r.contact||who(r);
 let hash=0;for(const c of String(r.contact_id??name))hash=(hash*31+c.codePointAt(0))%8;
 return uxBtn(act,id,stamp(hash)+esc(name)+(r.urgent?'<span class="flag" aria-label="Срочно" title="Срочно">!</span>':''),'','company');
}
const uxValue=v=>v==null||v===''?'—':typeof v==='number'?v.toLocaleString('ru-RU',{maximumFractionDigits:8}):typeof v==='object'?JSON.stringify(v):String(word(v));
const uxItem=(t,k)=>t?.fields?.[k]??t?.[k];
const uxDesc=r=>historicalTables(publishedFields(),[r]).flatMap(f=>list(r.tables?.[f.key]).map(t=>f.fields.map(c=>uxItem(t,c.key)).filter(v=>v!=null).slice(0,2).map(v=>esc(uxValue(v?.value??v))+(v?.unit?' '+esc(v.unit):'')).join(' · '))).join('<br>')||esc(uxValue(val(r,'business_outcome')));
function uxFact(v,aid,inline=false){
 const value=esc(uxValue(v&&Object.hasOwn(v,'value')?v.value:v))+(inline&&v?.unit?' '+esc(v.unit):'');
 const refs=[v?.source].flat().filter(Boolean).map(s=>typeof s==='string'?{source_id:s}:s).filter(s=>s.source_id);
 return refs.length?refs.map((s,i)=>uxBtn('fact-source',JSON.stringify([s.attempt_id||aid,s.source_id]),(i?'':value)+' '+ic('wave'),'','pricebtn',`aria-label="Открыть источник · ${value}"`)).join(' '):value;
}
function resultsUI(){
 const overview=S.mode==='home',ref=S.mode==='refusals',f=plainFilters(),count=Object.keys(f).length;
 const controls=overview?pick(S.uxDays,'Период статистики',[[7,'7 дней'],[30,'30 дней'],[90,'90 дней']],'days')+btn('q-contacts','Новый запуск','plus','btn main'):
   btn('ux-export','Экспорт','export','btn','id="export"'+(ref||!S.resultSnapshot||S.resultError||!S.rows.length?' disabled title="Выгрузка доступна для результатов воронки и таблицы"':''));
 const search=`<label class="search">${ic('search')}<input type="search" id="search" aria-label="Поиск по результатам" placeholder="${ref?'Поиск по отказам':'Контакт или позиция'}" value="${esc(ref?S.uxRef:f.q)}"></label>`;
 const urgent=f.urgent==='true';
 const tools=overview?'<button type="button" class="muted sm desktop" data-act="refresh" title="Обновить данные" id="ux-updated">Обновить</button>':`<div class="actions">${search}${ref?'':btn('ux-urgent','Срочно','','btn'+(urgent?' checked':''),`aria-pressed="${urgent}"`)+btn('ux-filter','Фильтры'+(count?' · '+count:''),'filter')}</div>`;
 const top=head('Результаты',(window.dualSettings?.entry('reports')||'')+controls)+`<div class="between contenthead result-tools">${uxTabs([['home','Обзор'],['board','Воронка'],['list','Таблица'],['refusals','Отказы']],S.mode,'mode')}${tools}</div>`;
 if(overview)return top+'<div id="overview" aria-busy="true"><p class="box pad" role="status">Загружаем статистику…</p></div>';
 if(S.resultError)return top+'<div id="results-error" role="alert">'+empty('Не удалось загрузить результаты',S.resultError+' Фильтры сброшены. Выгрузка недоступна до обновления данных.',button('retry-results','Загрузить заново','refresh'))+'</div>';
 const strip=ref?'':`<div class="actions filterstrip">${Object.entries(f).map(([k,v])=>uxBtn('ux-remove',k,esc(names[k]||k)+' · '+esc(word(v))+ic('x'),'','btn small')).join('')}${count?btn('reset-filters','Сбросить всё','','txtbtn'):''}</div>`;
 return top+strip+`<div id="rows">${uxRows()}</div><div class="actions ux-more">${btn("refresh","Обновить","retry","btn small")}</div>`;
}
function uxRows(){
 if(S.mode==='refusals'){
   const q=(S.uxRef||'').trim().toLowerCase();
   const rr=S.refusals.flatMap((r,i)=>[who(r),r.phone_e164,word(r.reason),r.quote].join(' ').toLowerCase().includes(q)?[[uxCompany(r,'refusal',i),`<span class="time">${esc(r.phone_e164||'—')}</span>`,`<span class="state">${ic('off','sub')}${esc(uxValue(r.reason||r.kind))}</span>`,esc(r.scope?word(r.scope):date(r.occurred_at||r.created_at)),endCell(r.attempt_id?uxBtn('attempt',r.attempt_id,'Открыть',r.audio_ref?'wave':'doc','txtbtn'):'—')]]:[]);
   return rr.length?'<p class="tip refhint">Отдельный реестр отказов кампании. Откройте карточку, чтобы проверить причину и источник.</p>'+uxTable([['Предприятие'],['Телефон','extra'],['Причина','info'],['Область или время'],['Материалы']],rr):empty(q?'Ничего не найдено':'В кампании нет отказов');
 }
 const rows=S.rows;
 if(!rows.length)return empty(Object.keys(plainFilters()).length?'По этим условиям ничего нет':'В кампании пока нет результатов','Результаты появятся после обработки звонков.',Object.keys(plainFilters()).length?button('reset-filters','Сбросить фильтры'):'','board');
 const tail=`<div class="foot">Показано ${rows.length} из ${esc(S.total??rows.length)} · Последняя карточка каждого контакта в запуске</div>`;
 if(S.mode==='board'){
   const stages=[...new Set([...list(S.c.blocks.funnel.stages),...rows.map(r=>val(r,'stage'))].filter(Boolean))];
   const group=(s,arr)=>`<section class="lane"><div class="lanehead"><span class="count">${arr.length}</span><h3>${esc(s||'Без бизнес-этапа')}</h3></div>${arr.map(([r,i])=>uxBtn('result',i,`<span class="company flex">${stamp(i)}${esc(who(r))}</span><span class="muted sm">${uxDesc(r)}</span><span class="tkfoot">${ic(r.urgent?'warn':'done',r.urgent?'accent':'sub')} ${esc(uxValue(val(r,'next_action')))}</span>`,'','box ticket')).join('')||'<p class="sm">Нет контактов</p>'}</section>`;
   if(rows.some(r=>!val(r,'stage')))stages.push('');
   return `<div class="board-switch">${select('Этап воронки','board-stage',[['-1','Все этапы'],...stages.map((s,i)=>[String(i),s||'Без бизнес-этапа'])],'-1','id="board-stage"')}</div><div class="board agroboard ux-board">${stages.map(s=>group(s,rows.map((r,i)=>[r,i]).filter(([r])=>(val(r,'stage')||'')===s))).join('')}</div>`+tail;
 }
 const schemas=historicalTables(publishedFields(),rows);
 const columns=[...new Set(rows.flatMap(r=>Object.keys(r.fields||{})))].filter(k=>k!=='enterprise').map(k=>publishedFields().find(f=>f.key===k)||{key:k});
 const renderTable=f=>{
   const fields=f.fields;
   const data=rows.flatMap((r,i)=>{
     const items=list(r.tables?.[f.key]??val(r,f.key)??(f.key==='items'?r.items:undefined));
     return (items.length?items:[null]).map(t=>{
       const cells=fields.map(c=>uxFact(uxItem(t,c.key),r.attempt_id,!c.unit));
       const mobile=fields.slice(1).map(c=>uxItem(t,c.key)).filter(v=>v!=null).map(v=>' · '+uxFact(v,r.attempt_id,true)).join('');
       if(cells.length)cells[0]+=`<span class="mobile ux-inline">${mobile}</span>`;
       return [uxCompany(r,'result',i),...cells,`<span class="sm">${esc(uxValue(val(r,'stage')))}</span><p class="xs">${esc(uxValue(val(r,'next_action')))}</p>`,endCell(t?.item_id?`<span class="sr">${esc(t.item_id)}</span>`:'')];
     });
   });
   return `<div class="lot-table">${uxTable([['Предприятие'],...fields.map((c,i)=>[esc(c.label||c.key)+(c.unit?', '+esc(c.unit):''),i===0?'info':'']),['Этап / Действие',fields.length?'extra':'info'],['']],data)}</div>`;
 };
 const base=uxTable([['Контакт'],['Запуск','info'],...axes.map(k=>[esc(names[k]||k)]),...columns.map(f=>[esc(f.label||f.key)])],rows.map((r,i)=>[uxCompany(r,'result',i),esc(r.run_id),...axes.map(k=>esc(uxValue(val(r,k)))),...columns.map(f=>uxFact(r.fields?.[f.key],r.attempt_id,true))]));
 return schemas.map(f=>(schemas.length>1?`<h3>${esc(f.label||f.key)}</h3>`:'')+renderTable(f)).join('')+(schemas.length?`<details class="ux-more"><summary>Карточки и четыре статуса</summary>${base}</details>`:base)+tail;
}
function uxFilters(){
 const f=S.filters;
 const fields=`<div class="legacy">${grid(input('Поиск','q',f.q,'search')+
    select('Менеджер при звонке','manager_id',[['','Все менеджеры'],...S.tree.managers.map(m=>[m.id,m.name])],f.manager_id)+
    select('Этап','stage',[['','Все этапы'],...S.c.blocks.funnel.stages],f.stage)+
    input('ID запуска','run_id',f.run_id)+input('Статус связи','technical_status',f.technical_status,'search','list="line-states"')+
    select('Статус отказа','refusal_status',[['','Любой'],['active','Активен'],['refused_non_target','Не подходит'],['refused_do_not_call','Больше не звонить']],f.refusal_status)+
    input('Итог','business_outcome',f.business_outcome)+input('Следующее действие','next_action',f.next_action,'search','list="next-actions"')+
    select('Срочность','urgent',[['','Любая'],['true','Срочно'],['false','Обычная']],f.urgent)+
    select('Полнота','incomplete',[['','Любая'],['true','Неполные'],['false','Полные']],f.incomplete),'three')}
    <datalist id="line-states">${options(['answered','no_answer','busy','failed','rejected','cancelled'].map(k=>[k,word(k)]))}</datalist>
    <datalist id="next-actions">${options(actions)}</datalist></div>`;
 dialog('Фильтры',fields,'Применить',async data=>{await getResults(Object.fromEntries(data));render();});
 $('#modal-form').dataset.filters='true';
}
async function uxResults(act,id){
 if(act==='ux-filter')return uxFilters();
 if(act==='ux-export')return dialog('Экспорт',`<p>Показанная выборка · ${S.rows.length} карточек. Выгрузка учитывает применённые фильтры.</p><div class="actions ux-more">${button('export','CSV · ZIP','download','csv')}${button('export','JSON','download','json')}</div>`);
 if(act==='ux-remove'||act==='ux-urgent'){
   const f={...S.filters};
   if(act==='ux-remove')delete f[id];else f.urgent=f.urgent==='true'?'':'true';
   await getResults(f);render();return;
 }
 if(act==='ux-review'||act==='ux-all'){
   S.mode='list';S.filters=act==='ux-review'?{next_action:'manager_review'}:{};
   await getResults();render();window.scrollTo(0,0);return;
 }
}
let uxQueryTimer;
document.addEventListener('input',e=>{
 const el=e.target;
 if(el.id!=='search')return;
 if(S.mode==='refusals'){S.uxRef=el.value;$('#rows').innerHTML=uxRows();return;}
 clearTimeout(uxQueryTimer);
 $('#export').disabled=true;
 const apply=()=>{
   if(!el.isConnected)return;
   if(busy){uxQueryTimer=setTimeout(apply,100);return;}
   if(el.value===(S.filters.q||'')){$('#export').disabled=!S.resultSnapshot||!S.rows.length;return;}
   task(async()=>{
     const q=el.value;
     await getResults({...S.filters,q});
     if(!el.isConnected)return;
     if(el.value!==q){uxQueryTimer=setTimeout(apply,50);return;}
     const focus=document.activeElement===el,caret=el.selectionStart;
     render();if(focus){$('#search').focus({preventScroll:true});$('#search').setSelectionRange(caret,caret);}
   });
 };
 uxQueryTimer=setTimeout(apply,300);
});
document.addEventListener('change',e=>{
 if(e.target.id==='board-stage')document.querySelectorAll('.ux-board .lane').forEach((el,i)=>el.hidden=e.target.value!=='-1'&&i!==Number(e.target.value));
});


const uxLocal=(t,tz=zone(),part='full')=>{
 const d=new Date(t);
 if(!t||!Number.isFinite(d.getTime()))return '—';
 const cfg={timeZone:tz,day:'2-digit',month:'2-digit',year:'numeric'};
 if(part==='day')return d.toLocaleDateString('sv-SE',cfg);
 if(part==='time')return d.toLocaleTimeString('ru-RU',{timeZone:tz,hour:'2-digit',minute:'2-digit'});
 return d.toLocaleString('ru-RU',{timeZone:tz,day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'});
};
function journalUI(){
 const modes=trainingEnabled()?tabs([['journal','Звонки'],['training','Тренировки']],S.tab,'journal-mode'):'';
 if(trainingEnabled()&&S.tab==='training')return `<div class="legacy">${modes}${trainingView()}</div>`;
 const job=S.job?panel('Решение по заданию',details(S.job),'Событие очереди может существовать без попытки.',button('clear-job','Убрать','close','','small')):'';
 const tz=S.uxDay?.tz||zone();
 const controls=(S.uxDay?btn('ux-home','К статистике','chart'):'')+(S.contact!=null?btn('all-calls','Все звонки','phone'):'');
 const scope=S.contact!=null?'Контакт '+esc(S.contact):S.uxDay?esc(S.uxDay.day):'Вся кампания';
 return head('Журнал звонков',controls,scope+' · '+esc(tz))+modes+job+
  `<div class="between contenthead logtools">${uxTabs([['','Все звонки'],['record','С аудио'],['ref','Отказы'],['miss','Недозвоны']],S.uxStatus,'ux-logtype')}<div class="actions">${S.uxDay?btn('all-calls',esc(S.uxDay.day),'x','btn small'):''}<label class="search">${ic('search')}<input type="search" id="logsearch" aria-label="Поиск по журналу" placeholder="Предприятие или номер" value="${esc(S.uxSearch)}"></label></div></div><div id="journalrows">${uxJournalRows()}</div>
  <div id="tracks" class="legacy ${S.selected.length===2?'compare':''}">${S.selected.map(trackView).join('')}</div>`;
}
function uxJournalRows(){
 const kind=S.uxStatus,tz=S.uxDay?.tz||zone();
 const filtered=S.attempts.filter(r=>(!S.uxDay||uxLocal(r.started_at,tz,'day')===S.uxDay.day)&&(!kind||(kind==='record'?r.recording_state==='ready':kind==='ref'?r.has_refusal:!r.answered_at&&!!r.ended_at))&&[who(r),r.phone_e164,r.run_id,r.attempt_id,r.contact_id].join(' ').toLowerCase().includes(S.uxSearch.trim().toLowerCase())).sort((a,b)=>Date.parse(b.started_at)-Date.parse(a.started_at));
 S.uxPage=Math.max(0,Math.min(S.uxPage,Math.ceil(filtered.length/14)-1));
 const offset=S.uxPage*14,rows=filtered.slice(offset,offset+14);
 if(!rows.length)return empty('Нет попыток',S.job?'Для задания звонков ещё не было.':'Измените условия или вернитесь к полному журналу.',btn('all-calls','Все звонки'),'phone');
 return uxTable([['Предприятие'],['Связь','info'],['Разговор','extra'],['Материалы'],['Начало']],rows.map(r=>{
   const recorded=r.recording_state==='ready',seconds=(Date.parse(r.ended_at)-Date.parse(r.answered_at))/1000;
   return [uxCompany(r),`<span class="state">${ic(r.answered_at?'phone':'off',r.answered_at?'accent':'sub')}${esc(word(r.status))}${recorded?'<span class="mobile"> · Аудио</span>':''}</span>`,seconds>=0?'<span class="mono sm">'+dur(Math.round(seconds))+'</span>':'—',recorded?`<span class="state">${ic('wave','accent')} Запись</span>`:r.answered_at?esc(recordingNames[r.recording_state]||'Нет записи'):'—',endCell(`<span class="time">${esc(uxLocal(r.started_at,tz))}</span>`+(S.selected.length===1&&S.selected[0].attempt_id!==r.attempt_id?uxBtn('compare',r.attempt_id,'Сравнить','','btn small'):''))];
 }))+`<div class="between pager"><span class="muted sm">${offset+1}–${offset+rows.length} из ${num(filtered.length)}</span><div class="actions">${btn('ux-prev','Назад','','btn small',offset?'':'disabled')}${btn('ux-next','Далее','','btn small',offset+14<filtered.length?'':'disabled')}</div></div>`;
}
document.addEventListener('input',e=>{
 if(e.target.id!=='logsearch')return;
 S.uxSearch=e.target.value;S.uxPage=0;$('#journalrows').innerHTML=uxJournalRows();
});
function uxOffers(r){
 return historicalTables(publishedFields(),[r]).flatMap(f=>list(r.tables?.[f.key]).map(t=>{
   const values=f.fields.filter(c=>uxItem(t,c.key)!=null);
   const item=c=>uxItem(t,c.key);
   const title=values.find(c=>['string','enum'].includes(c.type)&&typeof item(c).value==='string'&&item(c).value.trim());
   const numbers=values.filter(c=>c.type==='number'&&item(c).value!=null);
   const rest=values.filter(c=>c!==title&&!numbers.includes(c));
   const amount=numbers.map((c,i)=>{
     const unit=i?item(numbers[i-1]).unit:null;
     const separator=unit&&String(item(c).unit||'').endsWith('/'+unit)?'×':'·';
     return (i?`<span class="muted">${separator}</span>`:'')+`<span title="${esc(c.label||c.key)}">${uxFact(item(c),r.attempt_id,true)}</span>`;
   }).join('');
   return `<article class="offer"><div class="between"><h3>${title?uxFact(item(title),r.attempt_id,true):esc(f.label||f.key)}</h3><span class="kicker">${esc(t.item_id)}</span></div>
    ${amount?`<div class="offerval">${amount}</div>`:''}
    ${rest.length?`<p class="sm">${rest.map(c=>esc(c.label||c.key)+' · '+uxFact(item(c),r.attempt_id,true)).join(' · ')}</p>`:''}
    <details><summary class="txtbtn sm">Поля и источники</summary><dl>${values.map(c=>pair(esc(c.label||c.key),fact(item(c),r.attempt_id))).join('')}</dl></details></article>`;
 })).join('');
}
function uxSelectTrack(index){
 const chooser=$('#ux-track');
 if(!chooser)return;
 if(chooser.value!==String(index))chooser.value=String(index);
 for(const player of modal.querySelectorAll('.audiobox audio')){
   player.hidden=player.id!=='ux-audio-'+index;
   if(player.hidden)player.pause();
 }
}
modal.addEventListener('change',e=>{if(e.target.id==='ux-track')uxSelectTrack(e.target.value);});
function uxAudio(a){
 const tracks=a.tracks.map((t,i)=>[i,t.direction==='in'?'Собеседник':'Менеджер']);
 return `<div class="audiobox"><div class="between"><strong class="sm">Запись разговора</strong>
  <select id="ux-track" class="muted xs" aria-label="Звуковая дорожка">${opts(tracks,0)}</select></div>
  ${a.tracks.map((t,i)=>`<audio aria-label="${tracks[i][1]}" controls ${i?'hidden':''} preload="metadata" id="ux-audio-${i}" src="/api${campaign('/attempts/'+enc(a.attempt_id)+'/audio/'+enc(t.track_id))}"></audio>`).join('')}</div>`;
}
function uxAxes(r){
 return `<dl class="axis">${axes.map((k,i)=>pair(['Статус связи','Этап воронки','Дальше','Отказ'][i],esc(uxValue(val(r,k))))).join('')}</dl>`;
}
function uxResultDetails(r,title){
 const facts=Object.entries(r.fields||{}).map(([k,v])=>pair(esc(publishedFields().find(f=>f.key===k)?.label||k),fact(v,r.attempt_id))).join('');
 dialog(title,`<div class="stack"><div class="actions">${r.attempt_id?button('attempt','Открыть звонок','time',r.attempt_id,'main'):''}${r.contact_id!=null?button('contact-history','Найти звонки','phone',r.contact_id):''}
  ${r.source_id&&r.attempt_id?button('fact-source','Проверить цитату','wave',JSON.stringify([r.attempt_id,r.source_id])):''}</div>
  ${r.quote?`<p>${esc(r.quote)}</p>`:''}${uxOffers(r)}${r.axes?uxAxes(r):''}<dl>${facts}</dl>
  <details><summary>Все данные</summary>${details(r)}</details></div>`,'',null,'side');
}
async function uxCall(id,evidence=null){
 const a=await api(campaign('/attempts/'+enc(id)));
 if(a.campaign_id!==S.c.id||a.attempt_id!==id)throw Error('Попытка принадлежит другой кампании.');
 const r=a.result||{},ready=a.recording_state==='ready'&&list(a.tracks).length;
 const focus=evidence?.utterance?.utterance_id??evidence?.utterance_id??evidence?.utterances?.[0]?.utterance_id;
 const tab=focus!=null?'script':evidence?.kind==='tool'?'api':'summary';
 const audio=ready?uxAudio(a):`<p class="tip ux-more">${esc(recordingNames[a.recording_state]||'Нет записи')}</p>`;
 const script=list(a.utterances).map((u,i)=>{
   const n=list(a.tracks).findIndex(t=>t.track_id===u.track_id);
   const target=focus!=null&&u.utterance_id===focus;
   const offset=(target&&evidence.track_id===u.track_id?evidence.audio_start_ms:null)??u.audio_start_ms??(u.start_ms-a.tracks?.[n]?.start_ms);
   const time=u.start_ms==null?'—':dur(Math.max(0,Math.floor(u.start_ms/1000)));
   const seek=ready&&n>=0&&Number.isFinite(offset)&&offset>=0?uxBtn('ux-seek',n+':'+offset,time,'','mono timebtn',`aria-label="Воспроизвести с ${time}"`):`<span class="mono">${time}</span>`;
   return `<div class="utter${target?' focus':''}" tabindex="-1">${seek}<div><strong class="sm">${esc(u.direction==='in'?'Собеседник':u.direction==='out'?'Менеджер':word(u.speaker))}</strong><p>${esc(u.text)}</p></div></div>`;
 }).join('');
 const sources=list(a.sources).map(s=>uxBtn('fact-source',JSON.stringify([id,s.source_id]),esc(s.field||s.source_id),'wave','btn small')).join('');
 const apiLog=list(a.tools).map(t=>`<div class="note"><strong>${esc(t.tool_id||t.tool_call_id)}</strong><p class="tip">${esc(word(t.status))}</p>${details(t)}</div>`).join('');
 const name=r.enterprise||a.enterprise||a.phone_e164||who(a);
 const employee=S.tree.managers.find(m=>m.id===a.manager_id)?.name;
 const compare=S.selected.length===1&&S.selected[0].attempt_id!==id;
 dialog(name,`<div class="between sm"><span class="muted">${esc(uxLocal(a.started_at,S.uxDay?.tz||zone()))}${employee?' · '+esc(employee):''}</span><span class="mono">${esc(a.run_id)}</span></div>
 <p class="sm">${esc(a.mode==='browser_test'?'Тестовый разговор':a.phone_e164||'Номер недоступен')} · ${esc(word(a.status))}</p>${audio}
 <div class="calltabs">${uxTabs([['summary','Карточка'],['script','Расшифровка'],['api','Лог API']],tab,'ux-calltab')}</div>
 ${evidence?`<details class="ux-source"><summary>Источник · ${esc(evidence.quote||evidence.source_id)}</summary>${details(evidence)}</details>`:''}
 <div class="callsection" data-part="summary" ${tab==='summary'?'':'hidden'}>
 <div class="callsummary">${a.refusal?`<p>${esc(word(a.refusal.reason))} · ${esc(a.refusal.quote)}</p>`:''}${uxOffers(r)}${uxAxes({...r,technical_status:a.status})}
 ${r.fields?`<dl>${Object.entries(r.fields).map(([k,v])=>pair(esc(publishedFields().find(f=>f.key===k)?.label||k),uxFact(v,id,true))).join('')}</dl>`:''}
 <div class="actions">${sources}</div></div></div>
 <div class="callsection" data-part="script" ${tab==='script'?'':'hidden'}>${script||'<p class="tip">У этой попытки нет расшифровки.</p>'}</div>
 <div class="callsection" data-part="api" ${tab==='api'?'':'hidden'}>${apiLog||'<p class="tip">Внешних запросов в этой попытке нет.</p>'}</div>
 <div class="actions ux-more">${a.contact_id!=null?button('contact-history','Найти звонки','phone',a.contact_id):''}${button('ux-tracks','Подробности и сравнение','time',id)}${compare?button('compare','Сравнить','',id,'main'):''}</div>`,'',null,'side');
 if(focus!=null){
   const line=$('#dialog .utter.focus');
   if(!line)throw Error('Реплика недоступна в этой версии расшифровки.');
   line.focus({preventScroll:true});line.scrollIntoView({block:'nearest'});
   const seek=line.querySelector('[data-act=ux-seek]');
   if(seek)uxSeek(seek.dataset.id,false);
 }
}
function uxSeek(id,play){
 const [index,ms]=id.split(':').map(Number),player=$('#ux-audio-'+index);
 if(!modal.open||!player||!Number.isFinite(ms)||ms<0)throw Error('Дорожка недоступна.');
 for(const a of document.querySelectorAll('audio'))a.pause();
 uxSelectTrack(index);player.currentTime=ms/1000;
 if(play)return player.play().catch(()=>{throw Error('Не удалось воспроизвести запись.');});
}
async function uxAction(act,id,b){
 switch(act){
 case 'ux-calltab':
   for(const el of modal.querySelectorAll('[data-part]'))el.hidden=el.dataset.part!==id;
   for(const el of modal.querySelectorAll('.calltabs button'))el.setAttribute('aria-pressed',String(el===b));
   return;
 case 'ux-seek':
   for(const line of modal.querySelectorAll('.utter'))line.classList.toggle('focus',line.contains(b));
   return uxSeek(id,true);
 case 'ux-tracks':return openAttempt(id);
 case 'ux-prev':case 'ux-next':case 'ux-logtype':
   if(act==='ux-logtype'){S.uxStatus=id;S.uxPage=0;render();[...document.querySelectorAll('.logtools .tabs button')].find(t=>t.dataset.id===id)?.focus({preventScroll:true});return;}
   S.uxPage+=act==='ux-prev'?-1:1;$('#journalrows').innerHTML=uxJournalRows();$('.logtools').scrollIntoView();return;
 case 'ux-resetgoal':case 'ux-formula':case 'ux-metric':case 'ux-day':return uxStatsAction(act,id);
 default:return uxResults(act,id);
 }
}


const statLabels=['Все звонки','Ответили','Доля ответов','Средний разговор','Конверсия в цель','Согласованные перезвоны','Отказы'];
const statKeys=['calls','answered','answer_rate_pct','avg_talk_sec','conversion_pct','callbacks','refusals'];
const fmt=(n,i)=>n==null?'—':i===3?dur(Math.round(n)):i===2||i===4?pct(n):num(n);
const uxDate=(start,i)=>new Date(Date.parse(start+'T00:00:00Z')+86400000*i).toISOString().slice(0,10);
const uxLabel=(s,year=false)=>new Date(s+'T00:00:00Z').toLocaleDateString('ru-RU',{timeZone:'UTC',day:'numeric',month:'short',...(year?{year:'numeric'}:{})}).replace(/\.$/,'');
const uxRange=p=>uxLabel(p.start)+' – '+uxLabel(p.end);
// This choice belongs to the current tab and campaign. Never write it into the published funnel.
const overviewGoals=new Map();
let overviewRequest=null,overviewData=null;
function cancelOverview(){overviewRequest?.abort();overviewRequest=null;overviewData=null;}
async function loadOverview(){
 const node=$('#overview'),cid=S.c.id;
 if(!node)return;
 cancelOverview();
 const request=overviewRequest=new AbortController(),q=new URLSearchParams({days:S.uxDays});
 if(S.uxGoal)q.set('goal_stage',S.uxGoal);
 node.setAttribute('aria-busy','true');
 node.innerHTML='<p class="box pad" role="status">Загружаем статистику…</p>';
 const timeout=setTimeout(()=>request.abort(),15000);
 try{
   const data=await api(campaign('/statistics?'+q),'GET',undefined,false,request.signal);
   if(!node.isConnected||request!==overviewRequest||S.c?.id!==cid)return;
   if(data.campaign_id!==cid||(data.state!=='unpublished'&&data.days!==S.uxDays))throw Error('Не удалось подтвердить период или кампанию.');
   if(data.state==='unpublished'){
     node.innerHTML=empty('Здесь появятся результаты','Сначала подготовьте и опубликуйте сценарий.',uxBtn('page',0,'Настроить кампанию','edit'));
     return;
   }
   if(data.state!=='ready'||![data.current,data.previous].every(p=>statKeys.every(k=>p?.series?.[k]?.length===S.uxDays)))throw Error('Доступны не все показатели за период.');
   overviewData=data;S.uxGoal=data.goal_stage||'';
   if(S.uxGoal)overviewGoals.set(cid,S.uxGoal);else overviewGoals.delete(cid);
   $('#ux-updated').textContent=uxLabel(data.current.end)+' · '+data.timezone;
   showOverview();
 }catch(e){
   if(node.isConnected&&request===overviewRequest&&e.path==='goal_stage'&&S.uxGoal){
     overviewGoals.delete(cid);S.uxGoal='';flash('Список этапов изменился. Выберите цель заново.');void loadOverview();return;
   }
   if(node.isConnected&&request===overviewRequest)node.innerHTML='<div role="alert">'+empty('Статистика временно недоступна',e.message,btn('refresh','Повторить','retry')+(S.uxGoal?btn('ux-resetgoal','Сбросить цель') :''))+'</div>';
 }finally{
   clearTimeout(timeout);if(request===overviewRequest)node.removeAttribute('aria-busy');
 }
}
function uxDelta(a,b,i){
 if(a==null||b==null||(!b&&i!==2&&i!==4))return '—';
 const rate=i===2||i===4,d=rate?a-b:100*(a-b)/b;
 return (d>0?'+':'')+(rate?num(+d.toFixed(1))+' п. п.':pct(d));
}
function showOverview(){
 const {current,previous,review,recent,goal_options,timezone}=overviewData;
 const t=current.totals;
 const metric=i=>{
   const k=statKeys[i],v=t[k],delta=uxDelta(v,previous.totals[k],i);
   return uxBtn('ux-metric',i,`<span class="mlabel">${ic(['phone','pick','ring','duration','chart','clock','off'][i])}${statLabels[i]}</span><span class="metricval"><span class="number">${fmt(v,i)}</span><span class="delta" title="${delta==='—'?'Нет базы для сравнения':'К предыдущему периоду'}">${delta}</span></span>`,'','metric',`aria-pressed="${i===S.uxMetric}"`);
 };
 const series=statKeys[S.uxMetric];
 const overview=`<section class="box" aria-label="Показатели звонков"><div class="metrics">${[0,1,2,3].map(metric).join('')}</div>
 <div class="plot" id="plot"></div>${t.test_calls!=null?`<p class="tip pad">Из них тестовых разговоров: ${num(t.test_calls)}</p>`:''}<div class="legend"><span><i></i>${uxRange(current)}</span><span class="prev"><i></i>${uxRange(previous)}</span>${ib('ux-formula','Как считаются показатели','help','iconbtn explain')}</div></section>`;
 const latest=`<div class="sectionhead between"><h2>Последние звонки</h2>${uxBtn('page',3,'В журнал '+ic('arrow'),'','txtbtn')}</div>`+
  (list(recent).length?uxTable([['Предприятие'],['Итог','info'],['Следующий шаг','extra'],['Звонок']],recent.map(r=>[uxCompany(r),esc(r.subject||word(r.status)),`<span class="state">${ic(r.next_action?'done':'off','muted')}${esc(uxValue(r.next_action))}</span>`,endCell(`<span class="time" title="${esc(uxLocal(r.started_at,timezone))}">${esc(uxLocal(r.started_at,timezone,'time'))}</span>`)])):'<p class="box pad">В кампании ещё нет звонков.</p>');
 const business=`<div class="sectionhead between"><h2>Результаты за период</h2><span class="muted sm">${esc(current.start)} — ${esc(current.end)} · ${esc(timezone)}</span></div>
 <section class="box ux-biz"><div class="metrics">${[4,5,6].map(metric).join('')}</div><div class="between">
 <label class="field"><span>Целевой этап</span><select id="ux-goal">${opts([['','Выберите этап'],...goal_options.map(s=>[s,s])],S.uxGoal)}</select></label>
 <span>${!S.uxGoal?'Выберите цель для расчёта конверсии':t.eligible?'Достигли цели '+fmt(t.goal_hits,0)+' из '+fmt(t.eligible,0):'Нет обработанных разговоров'}</span>
 <span class="muted sm">Нецелевые · ${num(t.non_target)} &nbsp; Не звонить · ${num(t.do_not_call)}</span></div></section>`;
 const pending=`<div class="sectionhead between"><h2>На проверке <span class="count">${num(review.total)}</span></h2><span class="muted sm">Вся кампания</span></div>`+
   (review.rows.length?uxTable([['Контакт'],[esc(review.subject_label),'info'],['Этап','extra'],['Начало'],['']],review.rows.map(r=>[uxCompany(r),esc(r.subject||'—'),esc(r.stage||'—'),esc(uxLocal(r.started_at,timezone)),uxBtn('attempt',r.attempt_id,'Открыть','right','txtbtn')])):'<p>Все результаты разобраны</p>')+
   `<div class="actions ux-more">${btn('ux-review','Все на проверке','filter')}${btn('ux-all','Все результаты','arrow')}${btn('refresh','Обновить','retry')}</div>`;
 const values=`<details class="ux-measures"><summary>${statLabels[S.uxMetric]} по дням</summary><div class="scroll"><table><thead><tr><th>Дата</th><th>${statLabels[S.uxMetric]}</th><th>Дата сравнения</th><th>Было</th></tr></thead><tbody>${current.series[series].map((n,i)=>`<tr><td>${uxBtn('ux-day',i,uxLabel(uxDate(current.start,i),true),'','txtbtn')}</td><td>${fmt(n,S.uxMetric)}</td><td>${uxLabel(uxDate(previous.start,i),true)}</td><td>${fmt(previous.series[series][i],S.uxMetric)}</td></tr>`).join('')}</tbody></table></div></details>`;
 $('#overview').innerHTML=overview+(t.calls?'':'<p class="tip">За выбранный период звонков нет</p>')+latest+business+values+pending;
 draw();
}
document.addEventListener('change',e=>{
 if(e.target.id==='days'){S.uxDays=Number(e.target.value);void loadOverview();}
 if(e.target.id==='ux-goal'){S.uxGoal=e.target.value;void loadOverview();}
});
async function uxStatsAction(act,id){
 if(act==='ux-resetgoal'){S.uxGoal='';return void loadOverview();}
 if(!overviewData)return;
 const {current,timezone}=overviewData;
 if(act==='ux-day'){
   const day=uxDate(current.start,Number(id));
   return navigate(()=>Object.assign(S,{page:3,tab:'journal',uxDay:{day,tz:timezone},uxSearch:'',uxStatus:'',uxPage:0,contact:null,job:null,selected:[]}));
 }
 if(act==='ux-metric'){
   S.uxMetric=Number(id);showOverview();
   $(`.metric[data-id="${id}"]`).focus({preventScroll:true});
   if(Number(id)>=4)$('#plot').scrollIntoView({block:'center'});
   return;
 }
 const t=current.totals;
 dialog('Как считаются показатели',`<div class="ux-help"><p>Учитываем начатые попытки ${t.test_calls!=null?"по текущий момент включительно":"за полные дни"} в часовом поясе ${esc(timezone)}. Звонок через полночь относится ко дню начала.</p>
 <p>Доля ответов — ${num(t.answered)} ответов из ${num(t.calls)} звонков. Средний разговор рассчитан от ответа до завершения по ${num(t.measured)} измерениям.</p>
 <p>Конверсия показывает долю достигших выбранного этапа среди ${num(t.eligible)} ответов с подходящим итогом. Перезвоны учитываются по согласованному времени, отказы — по реестру${t.test_calls!=null?" и сохранённым итогам тестов":""}.</p>
 <p>Сравниваем с предыдущими ${S.uxDays} днями.${t.test_calls!=null?" Сегодняшние показатели ещё могут измениться.":""} Для долей показываем разницу в процентных пунктах. Прочерк означает, что значения или базы для сравнения нет.</p>
 <p>Без итога · ${num(t.missing_results)}. Некорректная длительность · ${num(t.invalid_durations)}.</p></div>`);
}

function draw(){
 const plot=$('#plot');if(!plot||!overviewData)return;
 const w=plot.clientWidth,sm=w<=640,h=sm?166:215,l=sm?34:49,r=w-9,base=h-29,top=16;
const {current,previous,days}=overviewData,metric=S.uxMetric,k=statKeys[metric];
 const now=current.series[k],prev=previous.series[k];
 const dates=[previous,current].flatMap(p=>Array.from({length:days},(_,i)=>uxLabel(uxDate(p.start,i))));
 const peak=Math.max(0,...now,...prev);
 const step=metric===2||metric===4?25:Math.max(1,Math.ceil(peak/4)),max=step*4;
 const supplement=(p,i)=>metric===2?' ('+p.answered[i]+'/'+p.calls[i]+')':metric===4&&p.goal_hits[i]!=null?' ('+p.goal_hits[i]+'/'+p.eligible[i]+')':'';
 const x=i=>l+(r-l)*i/(days-1),y=n=>base-(base-top)*n/max;
const path=(a,fill=false)=>a.map((v,i)=>{
   if(v==null)return '';
   const start=a[i-1]==null,end=a[i+1]==null;
   return (start?'M':'L')+x(i).toFixed(2)+','+y(v).toFixed(2)+(fill&&end?'V'+base+'H'+x(i-(a.slice(0,i).reverse().findIndex(n=>n==null)<0?i:a.slice(0,i).reverse().findIndex(n=>n==null)))+'Z':'');
 }).join(' ');
 const dots=(a,color)=>a.map((v,i)=>v!=null&&((a[i-1]==null&&a[i+1]==null)||i===days-1&&a===now)?`<circle cx="${x(i)}" cy="${y(v)}" r="${i===days-1?4:2.5}" fill="var(--${color})" stroke="var(--paper)" stroke-width="1.6"/>`:'').join('');
 const lines=Array.from({length:5},(_,i)=>`<path d="M${l} ${y(i*step)}H${r}" fill="none" stroke="var(--edge)" ${i?'stroke-dasharray="3 4"':''}/><text x="0" y="${y(i*step)+4}">${fmt(i*step,metric)}</text>`).join('');
 const ticks=sm?4:days===7?7:8;
 const labels=Array.from({length:ticks},(_,j)=>{let i=Math.round((days-1)*j/(ticks-1));return `<text x="${x(i)}" y="${h-5}" text-anchor="${j===0?'start':j===ticks-1?'end':'middle'}">${dates[days+i]}</text>`}).join('');
 plot.innerHTML=`<svg viewBox="0 0 ${w} ${h}" class="chart" style="height:${h}px" tabindex="0" role="button" aria-label="${statLabels[metric]} по дням. Стрелки выбирают день, Enter открывает журнал."><defs><linearGradient id="wash" x1="0" y1="0" x2="0" y2="1"><stop stop-color="var(--line)" stop-opacity=".21"/><stop offset="1" stop-color="var(--line)" stop-opacity=".015"/></linearGradient></defs>${lines}${labels}
 <path d="${path(prev)}" stroke="var(--sub)" stroke-opacity=".85" stroke-width="1.5" stroke-dasharray="4.5 5" class="plotline"/>
 <path d="${path(now,true)}" fill="url(#wash)"/>
 <path d="${path(now)}" stroke="var(--line)" class="plotline" stroke-width="2.25"/>
 ${dots(now,'line')}${dots(prev,'sub')}
 <g id="pointer" opacity="0"><path y="0" stroke="var(--sub)" stroke-dasharray="3 3"/><circle fill="var(--line)" stroke="var(--paper)" stroke-width="2" r="5"/></g></svg><div class="tooltip" aria-live="polite" hidden></div>`;
 const svg=plot.querySelector('svg'),point=$('#pointer'),tip=$('.tooltip');let idx=days-1;
 function show(i){idx=Math.max(0,Math.min(days-1,i));let pos=x(idx);point.setAttribute('opacity','1');point.children[0].setAttribute('d','M'+pos+' '+top+'V'+base);point.children[1].setAttribute('cx',pos);point.children[1].setAttribute('cy',y(now[idx]));point.children[1].setAttribute('opacity',now[idx]==null?'0':'1');tip.hidden=false;
 tip.innerHTML=`<div class="between"><span class="accent">${dates[days+idx]}</span><b>${fmt(now[idx],metric)}${supplement(current.series,idx)}</b></div><div class="between muted"><span>${dates[idx]}</span><b>${fmt(prev[idx],metric)}${supplement(previous.series,idx)}</b></div><div class="xs muted" style="margin-top:7px">Открыть журнал →</div>`;tip.style.left=Math.max(0,pos+172<w?pos+10:pos-164)+'px'}
 function hide(){tip.hidden=true;point.setAttribute('opacity','0')}
 const position=e=>Math.round((e.clientX-svg.getBoundingClientRect().left-l)/(r-l)*(days-1));
 svg.onpointermove=e=>show(position(e));svg.onpointerleave=hide;svg.onblur=hide;svg.onfocus=()=>show(idx);svg.style.cursor='pointer';
 const openDay=()=>task(()=>uxStatsAction('ux-day',idx));
 svg.onclick=e=>{show(position(e));openDay()};
 svg.onkeydown=e=>{if(['ArrowRight','ArrowLeft','Enter',' '].includes(e.key))e.preventDefault();if(e.key==='ArrowRight')show(idx+1);if(e.key==='ArrowLeft')show(idx-1);if(e.key==='Enter'||e.key===' ')openDay();if(e.key==='Escape')hide()}
}
window.addEventListener('resize',draw);

task(async()=>{
 await reload(query.get('manager'),query.get('campaign'));
 const attempt=query.get('attempt');
 if(S.page===3&&attempt&&S.attempts.some(r=>r.attempt_id===attempt))await uxCall(attempt);
});
