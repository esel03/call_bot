'use strict';
// A tab only narrows server permissions. No model credentials or owner IDs enter the form.
window.dualSettings = (() => {
  const ops={profile_draft:'Инструкции менеджера',call_plan:'Индивидуальный план',
    turn_review:'Уточнения в разговоре',call_review:'Итоговая сверка'};
  const meanings={
    local:'Локальная проверка',checked:'Внешняя сверка выполнена',shadow:'Только сравнение',
    review_unavailable:'Итоговая сверка недоступна',complete:'Проверено',manual_review:'Нужен разбор',
    verified:'Проверено',superseded:'Исправлено позже',invalid_evidence:'Не подтверждён источник',
    unconfirmed:'Без устного подтверждения',unproven:'Нет надёжного основания',conflict:'Расхождение',
    unbound_item:'Не определена позиция',ambiguous:'Неоднозначный ответ',manual_edit:'Ручная правка сохранена',
    not_answered:'Ответ не получен',missing_snapshot:'Нет исходного снимка',no_transcript:'Нет стенограммы',
    nothing_permitted:'Нет разрешённых данных',revoked:'Доступ отозван',access_closed:'Доступ закрыт',
    no_key:'Провайдер не подключён',invalid_input:'Неверные данные',provider_failure:'Ошибка провайдера',
    deadline:'Срок истёк',budget:'Исчерпан лимит',sent:'Отправлено',done:'Готово',expired:'Срок истёк',
    cached:'Сохранённый результат',pending:'Ожидание',export_denied:'Передача запрещена',late:'Ответ опоздал',
    accept:'Согласен с предложением',keep:'Оставить действующее',review:'Для дальнейшего разбора',
    agree:'Согласуется',found:'Найден пропуск',missing:'Нет ответа',
    incomplete_profile:'Подготовка профиля недоступна без разрешения на роль, стиль, язык и описание.',
    not_published:'У кампании нет опубликованной версии.',
    missing_text:'Передача текста реплик запрещена. Сверка реплик пропускается.',
    hidden_fields:'Часть полей опроса скрыта. Для этой операции провайдер не получит ни одной реплики.',
    manual_if_unavailable:'Итоговая сверка обязательна. Если она недоступна, нужен ручной разбор.',
    mandatory_plan_disabled:'Индивидуальный план обязателен. Без него автоматический набор заблокирован.'};
  const fields={description:'Описание',role:'Роль',style:'Стиль',language:'Язык',text:'Фрагменты реплик',
    instructions:'Инструкции',stage:'Этап воронки',goal:'Цель',purpose:'Задача звонка'};
  const caption=v=>Object.hasOwn(meanings,v)?meanings[v]:word(v??'—');
  const label=key=>{
    if(Object.hasOwn(fields,key))return fields[key];
    const [parent,child]=String(key).split('.');
    const p=list(S.c.published_fields?.length?S.c.published_fields:S.c.blocks?.schema?.fields).find(f=>f.key===parent);
    return (child?list(p?.fields).find(v=>v.key===child):p)?.label||key||'Общее замечание';
  };
  const buttonFor=(type,id,title,css='')=>`<button class="btn ${css}" type="button" data-dual-${type}="${esc(id)}">${esc(title)}</button>`;
  const entry=(tab='access')=>S.tree?.studio?.public_demo?'':buttonFor('open',tab,tab==='reports'?'Проверка карточек':'Два контура');
  const examples=(c,value='')=>{
    const options=[['','Обычный разговор'],['empty','Учебная карточка без ответов']];
    if(c.template==='agro')options.push(['repeat','Повторный звонок · уточнить цену пшеницы'],
      ['vat','Повторный звонок · уточнить НДС для ячменя']);
    return `<div class="ds-example">${select('Сценарий проверки','dual_example',options,value)}
      <p class="hint">Для индивидуального плана выберите учебную карточку. Учебные примеры используют вымышленные значения без записи в очередь. Прайс и склад доступны только в обычном разговоре.</p></div>`;
  };
  function bindExample(form){
    const select=form?.elements.namedItem('dual_example');
    if(!select)return;
    const sync=()=>{
      for(const field of form.querySelectorAll('[name=price],[name=stock]')){
        field.disabled=!!select.value;
        if(field.disabled)field.checked=false;
      }
    };
    select.addEventListener('change',sync);sync();
  }
  const actionRow=(row)=>[esc(label(row.field)),row.item_id!=null?'позиция '+esc(row.item_id):''].filter(Boolean).join(' · ');
  const fmt=(value,unit)=>value==null?'—':esc(typeof value==='boolean'?(value?'Да':'Нет'):uxValue(value))+(unit?' '+esc(unit):'');
  function source(data,kind){
    if(!data?.quote)return '';
    return `<details class="ds-proof"><summary>${kind} · реплика ${esc(data.number)} · версия ${esc(data.revision)}</summary>
      <blockquote>«${esc(data.quote)}»</blockquote>
      <p class="hint">Абонент · символы ${esc(data.start)}–${esc(data.end)} · ${esc(data.turn_id)}</p></details>`;
  }
  function cardRows(card){
    const rows=[];
    for(const [key,value] of Object.entries(card||{})){
      if(Array.isArray(value)){
        for(const row of value)for(const [field,item] of Object.entries(row||{})){
          if(field!=='item_id'&&item!=null)rows.push([actionRow({field:key+'.'+field,item_id:row.item_id}),fmt(item)]);
        }
      }else if(value!=null)rows.push([esc(label(key)),fmt(value)]);
    }
    return rows.length?`<details><summary>Итоговая карточка · ${rows.length}</summary>${rows.map(([k,v])=>`<p>${k} · <b>${v}</b></p>`).join('')}</details>`:'';
  }
  function renderReport(r){
    const verification=r.verification||{}, checked=verification.state==='checked';
    const rows=list(r.changes), missing=list(r.missing), review=list(r.review);
    const notes=group=>group.map(f=>`<p class="ds-note">${actionRow(f)} · ${esc(caption(f.reason))}</p>`).join('');
    return `<div class="ds-report"><div class="actions">
      ${pill(caption(r.status),r.status==='complete'?'green':'')}
      ${r.stage?pill('Этап '+r.stage):''}${r.action?pill(caption(r.action)):''}</div>
      <p class="hint">Профиль ${esc(r.profile_version??'—')} · План ${esc(r.plan_revision??'—')} · Карточка ${esc(r.card_version??'—')}</p>
      <p>${esc(caption(verification.state||r.reason))}${checked&&verification.partial?' · только разрешённая часть разговора':''}</p>
      ${r.reason?`<p>Основание · ${esc(caption(r.reason))}</p>`:''}
      ${r.mandatory?'<p class="ds-warning">Обязательная проверка не завершена. Нужен ручной разбор.</p>':''}
      <p>${r.automatic_callback?'Перезвон запланирован по правилам кампании.':'Автоматический перезвон не назначен.'}
      ${r.late?'Поздних уточнений — '+esc(r.late)+'.':''}</p>
      ${cardRows(r.card)}
      <h3>История полей · ${rows.length}</h3>
      ${rows.map(c=>`<article class="ds-change"><div class="between"><strong>${actionRow(c)}</strong>${pill(caption(c.decision))}</div>
        <p>Было · ${fmt(c.previous,c.unit)} &nbsp; → &nbsp; ${c.decision==='verified'?'Принято':'Предложено'} · <b>${fmt(c.value,c.unit)}</b></p>
        ${Object.hasOwn(c,'current')?`<p class="ds-warning">Действующая правка · ${fmt(c.current,c.unit)}</p>`:''}
        ${source(c.source,'Основание')}${source(c.confirmation,'Подтверждение')}</article>`).join('')}
      <h3>Пропуски · ${missing.length}</h3>${notes(missing)}
      <h3>На разбор · ${review.length}</h3>${notes(review)}
      ${list(verification.decisions).length?`<details><summary>Предложения внешней модели</summary>
        ${verification.decisions.map(f=>`<p>${actionRow(f)} · ${esc(caption(f.verdict))}</p>`).join('')}</details>`:''}
    </div>`;
  }
  function training(report){
    dialog('Учебный отчёт','<p class="hint">Пробный звонок. Рабочие карточки и очередь не изменялись.</p>'+
      renderReport(report),null,null,'dual-sheet');
  }
  function diagnostics(info){
    if(!info)return '';
    const transport={
      unconfigured:'Внешний провайдер не подключён.',
      missing_socket:'Сокет провайдера недоступен.',
      isolated:'Используется изолированный обработчик.',
      configured:'Подключение настроено. Доступность провайдера здесь не проверяется.'
    };
    const notes=[transport[info.transport],
      info.executor?'Исполнитель очереди настроен. Готовность линии проверяется отдельно.':'Исполнитель автоматического обзвона отключён.'];
    if(info.optional_questions===0)notes.push('Условные вопросы не опубликованы. Модель может менять приоритет открытых вопросов.');
    else if(info.optional_questions>0)notes.push('Опубликовано условных вопросов — '+info.optional_questions+'.');
    return '<div class="ds-report"><strong>Конфигурация этого процесса</strong><p>'+
      notes.filter(Boolean).map(esc).join(' ')+'</p><p class="hint">Переключатели показывают разрешения. Фактические отправки отражены в журнале.</p></div>';
  }
  function access(data){
    return `<p class="hint">Профиль настраивается для всего рабочего пространства. Остальные разрешения действуют только для «${esc(S.c.name)}». Изменения доступа вступают в силу сразу.</p>
      ${diagnostics(data.diagnostics)}
      <div class="ds-grid">${Object.entries(ops).map(([key,title])=>{
        const cfg=data.operations[key];
        if(!cfg?.available)return `<section class="ds-op"><h3>${esc(title)}</h3><p class="muted">Только локально. Внешний доступ закрыт на сервере.</p></section>`;
        const warnings=list(data.diagnostics?.warnings?.[key]);
        return `<section class="ds-op" data-dual-op="${esc(key)}">
          <div class="between"><h3>${esc(title)}</h3>${pill(cfg.enabled?'Включено':'Выключено',cfg.enabled&&!warnings.length?'green':'')}</div>
          ${warnings.map(reason=>`<p class="ds-warning">${esc(caption(reason))}</p>`).join('')}
          <p>DeepSeek · ${cfg.mode==='CLOUD_SYNTHETIC'?'Учебные данные':'Разрешённые данные'}</p>
          <p class="hint">${cfg.shadow?'Только сравнение · ':cfg.required?'Обязательно · ':''}${esc(cfg.timeout)} с на запрос · до ${esc(cfg.limit)} запросов в сутки · хранение ${esc(cfg.retention_hours)} ч</p>
          <details><summary>Разрешённые поля · ${cfg.fields.length} из ${cfg.permitted.length}</summary>
          ${cfg.permitted.map(field=>`<label class="check"><input type="checkbox" value="${esc(field)}" ${cfg.fields.includes(field)?'checked':''}>
              ${esc(label(field))} <small class="muted">${esc(field)}</small></label>`).join('')}</details>
          <div class="actions">${buttonFor('save',key,cfg.enabled?'Сохранить поля':'Включить','main')}
            ${cfg.enabled?buttonFor('disable',key,'Отключить'):''}</div>
        </section>`;
      }).join('')}</div>`;
  }
  function addresses(report){
    const rows=new Map();
    for(const r of [...list(report.changes),...list(report.review),...list(report.missing)]){
      if(r.field)rows.set(JSON.stringify([r.field,r.item_id??null]),{field:r.field,item:r.item_id??null});
    }
    return [...rows.values()];
  }
  function reports(data,selected){
    if(!data.reports.length)return empty('Проверенных карточек пока нет','Здесь появятся итоги завершённых попыток. Учебные отчёты доступны на вкладке «Контакты».');
    return data.reports.map((r,i)=>{
      const fields=addresses(r.report), notes=list(r.annotations);
      return `<details class="ds-decision" ${i===selected?'open':''}><summary>Попытка ${esc(r.attempt)} · ${esc(caption(r.report.status))}</summary>
        ${renderReport(r.report)}
        <h3>Отметки проверяющего · ${notes.length}</h3>
        ${notes.map(n=>`<p>${esc(n.version)} · ${esc(n.author)} · ${actionRow({...n,item_id:n.item})} · ${esc(caption(n.disposition))}<br>${esc(n.reason)}</p>`).join('')}
        ${fields.length?`<div class="ds-review">
          ${select('Поле и позиция','f'+i,fields.map(({field,item},n)=>[n,(label(field)||field)+(item?' · '+item:'')]))}
          ${select('Решение','d'+i,['review','keep','accept'].map(k=>[k,caption(k)]))}
          ${box('Основание',`<textarea rows="2" name="r${i}" maxlength="500"></textarea>`)}
          <p class="hint">Отметка сохраняется отдельной версией. Она не меняет поле карточки и не назначает звонок.</p>
          ${buttonFor('note',i,'Сохранить отметку','main')}</div>`:''}</details>`;
    }).join('');
  }
  function audit(data){
    return data.audit.length?data.audit.map(row=>{
      const usage=row.usage||{};
      return `<div class="ds-audit"><div><b>${esc(ops[row.purpose]||row.purpose)}</b>
       <p class="hint">${esc(new Date(row.stamp*1000).toLocaleString('ru-RU'))}</p></div>
       <div>${esc(caption(row.state))} · ${esc(row.duration_ms)} мс
       ${usage.prompt_tokens!=null?`<p class="hint">Токены · вход ${esc(usage.prompt_tokens)}, ответ ${esc(usage.completion_tokens)}</p>`:''}</div></div>`;
    }).join(''):empty('Журнал пока пуст','Содержимое реплик и ключи в журнал не записываются.');
  }
  async function open(tab='access'){
    const c=S.c;
    if(!c||S.tree.studio?.public_demo)return;
    const path=campaign('/dual');
    let data=await api(path);
    if(c!==S.c)return;
    const tabs={access:'Доступ',reports:'Карточки',audit:'Журнал'};
    function render(selected=0){
      const body=tab==='access'?access(data):tab==='reports'?reports(data,selected):audit(data);
      dialog('Два контура · '+c.name,`<div class="ds-panel">
        <nav class="tabs">${Object.entries(tabs).map(([key,title])=>`<button type="button" data-dual-tab="${key}" aria-pressed="${key===tab}">${title}</button>`).join('')}</nav>
        ${body}</div>`,null,null,'dual-sheet');
      const panel=modal.querySelector('.ds-panel');
      panel.onclick=e=>{
        const el=e.target.closest('button');
        if(!el||c!==S.c)return;
        task(async()=>{
          const d=el.dataset;
          if(d.dualTab){tab=d.dualTab;render();return;}
          if(d.dualNote!==undefined){
            const i=Number(d.dualNote), r=data.reports[i], box=el.closest('.ds-review');
            const val=key=>box.querySelector('[name="'+key+i+'"]').value;
            const reason=val('r').trim();
            if(!reason)throw Error('Укажите основание отметки.');
            const field=addresses(r.report)[Number(val('f'))];
            data=await api(path+'/decisions/'+enc(r.decision),'POST',{version:r.annotations.at(-1)?.version??0,
              ...field,reason,disposition:val('d')});
            if(modal.open&&panel.isConnected)render(data.reports.findIndex(item=>item.decision===r.decision));
            return;
          }
          const op=d.dualSave||d.dualDisable;
          if(!op)return;
          const enabled=!!d.dualSave, current=data.operations[op];
          const fields=enabled?[...el.closest('.ds-op').querySelectorAll('input:checked')].map(v=>v.value):current.fields;
          if(enabled&&!fields.length)throw Error('Выберите хотя бы одно поле.');
          if(enabled&&op==='profile_draft'&&fields.length!==4)throw Error('Для подготовки нужны роль, стиль, язык и описание. Можно отключить подготовку целиком.');
          if(enabled&&!confirm('Разрешить DeepSeek обработку выбранных полей для «'+ops[op]+'»?'))return;
          data=await api(path,'POST',{operation:op,revision:current.revision,enabled,fields});
          if(modal.open&&panel.isConnected)render();
        });
      };
    }
    render();
  }
  document.addEventListener('click',e=>{
    const target=e.target.closest('[data-dual-open]');
    if(target)task(()=>open(target.dataset.dualOpen));
  });
  return {entry,examples,bindExample,training};
})();
