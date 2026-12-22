'use strict';
// A draft, an approved publication and a proposal have independent lifetimes.
window.managerAssistant = (() => {
  const names={role:'Роль',style:'Стиль',instructions:'Базовые инструкции'};
  const action=(id,label,primary=false,attrs='')=>
    `<button type="button" class="btn ${primary?'main':''}" data-assist="${esc(id)}" ${attrs}>${esc(label)}</button>`;
  const lines=fields=>Object.entries(names).map(([field,label])=>
    `<p><b>${label}</b> · ${esc(fields?.[field]||'—')}</p>`).join('');
  const losses=view=>list(view?.losses).map(r=>
    `<p class="ma-warning"><strong>${esc(r.label)} · лимит ${r.limit}.</strong> За пределами канала — ${esc(r.missing)}. Сократите текст до публикации.</p>`).join('');
  function compact(view){
    return `<details class="ma-context"><summary>Что увидит Qwen</summary>
      <h3>Полный профиль</h3>${lines(view.full)}
      <h3>Основной движок · план и реплики</h3>${lines(view.engine||view.phone)}
      <h3>Телефонная Studio · до 350 знаков инструкций</h3>${lines(view.phone)}
      <h3>Браузерная трубка</h3>${lines(view.browser||view.phone)}
      <h3>Текстовая Studio</h3>${lines(view.studio)}
      <p class="hint">При переполнении контекста сначала исключаются примеры и старые реплики. Если обязательные правила не помещаются, генерация отменяется.</p>
      <p class="hint">Для каждого хода выбираются до трёх подходящих веток и трёх возражений.</p>
    </details>${losses(view)}`;
  }
  function layers(data){
    if(!data)return '';
    const rules=row=>[...row.branches,...row.objections].map(rule=>
      `<p>${esc(rule.when)} → ${esc(rule.topic)}</p>`).join('');
    return `<div class="ma-layers">
      <h3>Менеджер · общие предпочтения</h3>${compact(data.manager)}
      <h3>Кампания · цель и правила</h3><p>${esc(data.campaign.role)} · ${esc(data.campaign.goal)}</p>
      <details><summary>Сценарий и начало разговора</summary><p>${esc(data.campaign.script)}</p>${rules(data.campaign)}</details>
      ${data.campaign.deferred&&(data.campaign.deferred.branches.length||data.campaign.deferred.objections.length)?
        `<details class="ma-context"><summary>${data.campaign.assisted?'Другие условия · выбираются по ходу разговора':'Условия вне первых трёх · прежний телефонный режим'}</summary>
          <p>${data.campaign.assisted?'Условия сохранены. При совпадении с репликой они получают приоритет.':'В действующем телефонном режиме эти условия не передаются модели.'}</p>
          ${rules(data.campaign.deferred)}</details>`:''}
      ${list(data.campaign.losses).map(r=>`<p class="ma-warning">Телефон и трубка · ${esc(r.field)} · ограничение ${esc(r.limit)} знаков или закрытые данные.</p>`).join('')}
      <h3>Пример задания · собеседник занят</h3>
      <p>Остановить опрос и завершить разговор. Не назначать перезвон без согласия.</p>
      <details><summary>Отобранные условия</summary>${rules(data.example)}</details>
      </div>`;
  }
  function compareText(old,fields,proposal){
    const changes=[];
    for(const [key,name] of Object.entries(names)){
      const split=s=>(s||'').split(/(?<=[.!?;])\s+|\n+/).map(v=>v.trim()).filter(Boolean);
      const left=split(old[key]), right=split(fields[key]);
      const reason=(row,removing)=>{
        if(!proposal)return removing?'прежняя редакция':'выбранная редакция';
        if(fields[key]!==proposal[key])return 'ваша правка';
        if(removing)return 'модель предложила исключить из прежней редакции';
        const refs=key==='instructions'?proposal.rules.filter(r=>row.includes(r.text)||r.text.includes(row)):[];
        return refs.map(r=>r.kind==='wish'?'ваше пожелание «'+r.source+'»':
          r.kind==='platform'?'правило платформы':'дополнение модели').join(', ')||'дополнение модели';
      };
      for(const row of left)if(!right.includes(row))changes.push(`<p>${name} · <del>${esc(row)}</del> · ${esc(reason(row,true))}</p>`);
      for(const row of right)if(!left.includes(row))changes.push(`<p>${name} · <ins>${esc(row)}</ins> · ${esc(reason(row,false))}</p>`);
    }
    return changes.join('')||'<p class="hint">Текст совпадает с текущей редакцией.</p>';
  }
  function origins(result){
    const source={platform:'Правило платформы',wish:'Ваше пожелание',addition:'Дополнение модели'};
    return result.rules.map(r=>`<p><b>${esc(source[r.kind])}</b>${r.source?' · «'+esc(r.source)+'»':''}
      ${r.when?' · '+esc(r.when):''} → ${esc(r.text)}</p>`).join('')+
      '<p class="hint">Фразы без ссылки на пожелание предложила модель. Изменённые вами поля помечаются отдельно.</p>';
  }
  function proposalView(d){
    if(!d.proposal)return '';
    const p=d.proposal.result;
    return `<div class="ma-columns">
      <article><h3>Ваше описание</h3><p>${esc(d.description)}</p></article>
      <article><h3>${d.active.version?'Публикация '+esc(d.active.version):'Текущий черновик'}</h3>${lines(d.active.profile)}</article>
      <article><h3>Предложение DeepSeek</h3>${Object.entries(names).map(([k,label])=>
        `<label class="check"><input type="checkbox" data-ma-use="${k}" checked> ${label}</label>
        <textarea aria-label="Предложение · ${label}" rows="${k==='instructions'?5:2}" data-ma-field="${k}">${esc(p[k])}</textarea>`).join('')}</article>
      </div>
      <div id="ma-changes">${compareText(d.active.profile,p,p)}</div>
      ${origins(p)}
      ${p.examples.length?`<details><summary>Примеры DeepSeek · без запуска Qwen</summary>${p.examples.map(x=>`<p>${esc(x)}</p>`).join('')}</details>`:''}
      ${p.conflicts.map((c,i)=>`<div class="ma-warning">${select(c.question,'resolution'+i,[['','Выберите ответ'],...c.options.map(v=>[v,v])])}</div>`).join('')}
      ${p.conflicts.length?action('resolve','Добавить решения в описание и пересмотреть'):''}
      <div id="ma-proposed-context">${compact(d.proposal.context)}</div>
      <p class="hint">После публикации общие предпочтения затронут кампании менеджера · ${esc(S.manager.campaigns.map(c=>c.name).join(', ')||'ещё не созданы')}.</p>
      <div class="actions">${action('compare','Сравнить ответы Qwen',true,'data-valid')}
      ${!p.conflicts.length&&!d.shadow?action('accept','Принять в черновик',false,'data-valid'):''}
      ${action('cancel','Отменить предложение')}</div>
      ${d.shadow?'<p class="hint">Режим сравнения. Применение отключено.</p>':''}`;
  }
  function inspection(d){
    const a=d.assessment;
    return `${a.excluded.map(r=>`<p class="ma-warning">Исключено из отправки и профиля · ${esc(r)}</p>`).join('')}
      ${a.conflicts.map((r,i)=>select(r.question,'issue'+i,[['','Выберите решение'],...r.options.map((v,j)=>[j,v])])).join('')}
      ${a.campaign.map((r,i)=>`<section class="ma-campaign"><b>Пожелание для отдельной кампании</b><p>${esc(r)}</p>
       ${select('Добавить только в сценарий','move'+i,[['','Выберите кампанию'],...S.manager.campaigns.map(c=>[c.id,c.name])])}
       ${action('move','Перенести в черновик кампании',false,'data-index="'+i+'" data-valid')}</section>`).join('')}
      ${a.fragments.length?'<h3>Пожелания для передачи</h3>'+a.fragments.map((r,i)=>`<label class="check"><input type="checkbox" checked value="${i}" data-ma-share>${esc(r)}</label>`).join(''):''}`;
  }
  async function mount(){
    const node=$('#manager-assistant');
    if(!node||!S.manager)return;
    const mid=S.manager.id, url='/managers/'+enc(mid)+'/assistant';
    let d;
    try{d=await api(url);}
    catch(err){node.textContent=err.message;return;}
    if(!node.isConnected)return;
    const one=q=>node.querySelector(q), all=q=>[...node.querySelectorAll(q)];
    const call=(name,data={})=>api(url+'/'+name,'POST',{version:d.version,revision:d.revision,...data});
    const stamp=()=>one('#ma-description').value;
    const inputState=()=>JSON.stringify([stamp(),S.p,all('textarea,select,input').map(el=>
      el.type==='checkbox'?el.checked:el.value)]);
    let pending=null;
    const updated=async(name,body)=>{
      const before=inputState(), result=await call(name,body);
      if(!node.isConnected)return false;
      if(S.dirty||inputState()!==before){
        d={...d,revision:result.revision,description:result.description,proposal:null};
        for(const el of all('[data-valid], [data-ma-field], [data-ma-use]'))el.disabled=true;
        one('#ma-status').textContent='Форма изменилась во время запроса. Ввод сохранён на экране. Проверьте и сохраните описание ещё раз.';
        return false;
      }
      d=result;page();return true;
    };
    const patch=()=>Object.fromEntries(all('[data-ma-use]:checked').map(i=>
      [i.dataset.maUse,one(`[data-ma-field="${i.dataset.maUse}"]`).value]));
    const edited=()=>all('[data-ma-field]').some(i=>i.value!==d.proposal?.result[i.dataset.maField]);
    const stale=()=>d.version!==S.manager?.version||!!S.dirty||stamp()!==d.description||
      (!d.proposal&&!!one('[data-ma-field]'));
    function page(){
      node.innerHTML=panel('Характер и манера разговора',`<div class="ma">
      ${box('Каким должен быть менеджер?',`<textarea id="ma-description" rows="3" maxlength="12000" placeholder="Например, на вы, коротко, без давления">${esc(d.description)}</textarea>`)}
      <div class="actions">${action('describe','Сохранить описание')}
        ${action('prepare',d.proposal?'Подготовить заново':'Подготовить инструкции',true,d.enabled?'':'disabled')}</div>
      <p class="hint">${d.enabled?'До отправки вы увидите точный состав данных.':'Внешняя подготовка выключена. Можно отредактировать профиль вручную.'}
       Описание сохраняется отдельно. Звонков и публикации не будет.</p>
      <div id="ma-status" role="status"></div><div id="ma-pending" aria-live="polite"></div>
      ${inspection(d)}${proposalView(d)}
      ${!d.proposal?action('compare','Сравнить черновик и публикацию в Qwen',false,'data-valid'):''}
      <div id="ma-answers" aria-live="polite"></div>
      ${!d.llm?'<p class="hint">Предпросмотр недоступен. Локальная Qwen не подключена.</p>':''}
      <h3>Черновик ${d.version} · ${d.active.version?'опубликована версия '+d.active.version:'ещё не опубликован'}</h3>${compact(d.context)}
      ${d.history.length?`<div class="actions">${select('Редакции профиля','publication',d.history.map(r=>[r.version,'Публикация '+r.version]))}
        ${action('restore','Сравнить и восстановить',false,'data-valid')}</div>`:''}
      </div>`);
      update();
    }
    function update(){
      for(const el of all('[data-valid]'))el.disabled=stale();
      one('#ma-status').textContent=stale()?
        (S.dirty||S.manager.version!==d.version?'Профиль изменён. Сохраните его и обновите данные.':
          'Описание изменилось. Сохраните его, чтобы уточнить пожелания.'):'';
    }
    page();
    node.oninput=event=>{
      update();
      if(event.target.matches('[data-ma-field],[data-ma-use]')){
        const chosen={...S.p,...patch()};
        one('#ma-changes').innerHTML=compareText(d.active.profile,chosen,d.proposal?.result)+
          (edited()?'<p class="hint">Есть ваши ручные изменения.</p>':'');
        one('#ma-proposed-context').textContent='Для сверки итогового текста нажмите «Сравнить ответы Qwen».';
        one('#ma-answers').replaceChildren();
      }
    };
    node.onclick=e=>{
      const btn=e.target.closest('[data-assist]');
      if(!btn)return;
      if(btn.dataset.assist==='stop'&&pending){
        btn.disabled=true;
        const job=pending;
        job.cancelled=true;
        job.stopping=call('stop',{event:job.event}).then(()=>api(url)).catch(report);
        return;
      }
      task(async()=>{
        const act=btn.dataset.assist;
        if(S.dirty||S.manager.version!==d.version)throw Error('Сначала сохраните профиль и обновите данные.');
        if(act==='prepare'||act==='describe'){
          const changed=stamp()!==d.description||(!d.proposal&&!!one('[data-ma-field]'));
          if(edited()&&(changed||act==='prepare')&&!confirm('Заменить внесённые вручную изменения в предложении?'))return;
          if(changed){
            if(!await updated('description',{description:stamp()}))return;
            if(d.assessment.conflicts.length||d.assessment.campaign.length||d.assessment.excluded.length)return;
          }
          if(act==='describe'){flash('Описание сохранено');return;}
          if(!d.enabled)return;
          const selection=all('[data-ma-share]:checked').map(el=>Number(el.value));
          const choices=d.assessment.conflicts.map((_,i)=>one('[name="issue'+i+'"]').value);
          if(choices.some(x=>x===''))throw Error('Ответьте на вопросы по спорным пожеланиям.');
          const params={selection,choices:choices.map(Number)};
          const fingerprint=inputState();
          const consent=await call('inspect',params);
          if(!node.isConnected||stale()||inputState()!==fingerprint)throw Error('Форма изменилась. Проверьте состав данных заново.');
          const attrs={description:'Пожелания',role:'Роль',language:'Язык',style:'Стиль'};
          const event=uuid().replaceAll('-','');
          return dialog('Передать эти данные в DeepSeek?',Object.entries(consent.payload).map(([k,v])=>
            `<h3>${esc(attrs[k])}</h3><p>${esc(v||'—')}</p>`).join('')+
            '<p class="hint">Профиль, права, голос и кампании останутся без изменений.</p>',
            'Передать и подготовить',async()=>{
              if(stale()||inputState()!==fingerprint)throw Error('Проверьте обновлённое описание.');
              modal.close();
              const job=pending={event,cancelled:false};
              one('#ma-pending').innerHTML=`<p>Идёт подготовка · ожидание до ${esc(d.timeout)} с</p>${action('stop','Остановить подготовку')}`;
              let result;
              try{
                result=await call('generate',{...params,event,consent});
              }catch(err){
                if(!job.cancelled)throw err;
              }finally{
                if(job.cancelled)result=await job.stopping;
                pending=null;
                one('#ma-pending')?.replaceChildren();
              }
              if(!node.isConnected||!result)return;
              if(stale()||inputState()!==fingerprint){
                if(result.proposal?.event===event){
                  try{result=await api(url+'/cancel','POST',{version:result.version,revision:result.revision});}
                  catch{throw Error('Форма изменилась. Поздний результат не показан. Обновите данные перед сохранением.');}
                }
                d={...d,revision:result.revision,proposal:null};
                update();
                one('#ma-status').textContent='Форма изменилась. Позднее предложение не применено. Ваш текст оставлен на экране.';
                return;
              }
              d=result;page();
              if(job.cancelled)one('#ma-status').textContent='Подготовка отменена. Черновик и публикация не изменены.';
            });
        }
        if(act==='cancel'){
          if(edited()&&!confirm('Отменить предложение вместе с внесёнными правками?'))return;
          await updated('cancel');return;
        }
        if(stale())throw Error('Обновите описание и профиль.');
        if(act==='resolve'){
          const answers=d.proposal.result.conflicts.map((r,i)=>one('[name="resolution'+i+'"]').value);
          if(answers.some(x=>!x))throw Error('Уточните все спорные пожелания.');
          one('#ma-description').value+='\n'+answers.join('\n');
          update();return;
        }
        if(act==='compare'){
          const out=one('#ma-answers');out.textContent='Qwen формирует ответы для двух редакций…';
          const fields=d.proposal?patch():Object.fromEntries(Object.keys(names).filter(k=>S.p[k]).map(k=>[k,S.p[k]]));
          let data;
          try{data=await call('compare',{fields});}catch(err){out.textContent='';throw err;}
          if(stale()||(d.proposal&&JSON.stringify(patch())!==JSON.stringify(fields))){out.textContent='Редакция изменилась. Сравните заново.';return;}
          if(d.proposal)one('#ma-proposed-context').innerHTML=compact(data.context);
          out.innerHTML=data.available?`<h3>Ответы · ${esc(data.model)}</h3>
            <div class="ma-columns"><b>Абонент</b><b>Прежний профиль</b><b>С изменениями</b>
            ${[...data.rows,...list(data.extra)].map(r=>{
              const ending={busy:'Занят · опрос остановлен',do_not_call:'Запрет отмечен только в учебной сессии'}[r.training?.stopped];
              return `<p>${esc(r.input)}${ending?'<br><small>'+esc(ending)+'</small>':''}</p>`+
                [r.before,r.after].map(x=>`<p>${esc(x||'Не удалось получить ответ')}</p>`).join('');
            }).join('')}</div><p class="hint">Каждая реплика проверена в отдельной учебной сессии. В рабочую очередь ничего не записано.</p>`:esc(data.message);
          return;
        }
        if(act==='accept'){
          await call('accept',{event:d.proposal.event,fields:patch()});
          await sameCampaign();flash('Черновик обновлён. Для публикации откройте нужную кампанию.');return;
        }
        if(act==='move'){
          const i=btn.dataset.index, c=S.manager.campaigns.find(c=>c.id===one('[name="move'+i+'"]').value);
          if(!c)throw Error('Выберите одну кампанию.');
          if(!confirm('Перенести правило только в черновик «'+c.name+'»?'))return;
          const result=await call('move',{campaign:c.id,campaign_version:c.version,rule:d.assessment.campaign[i]});
          c.version=result.version;flash('Правило добавлено только в черновик выбранной кампании.');return;
        }
        if(act==='restore'){
          const old=d.history.find(r=>r.version===Number(one('[name=publication]').value));
          return dialog('Восстановить публикацию '+old.version+'?',compareText(S.p,old.fields)+
            '<p>Заменятся только роль, стиль и инструкции. Публикация выполняется отдельно.</p>',
            'Восстановить в черновик',async()=>{
              await call('restore',{publication:old.version});await sameCampaign();flash('Восстановлен черновик профиля');
            });
        }
      });
    };
  }
  return {mount,layers};
})();
