'use strict';
window.speedSettings=(()=>{
  const names={engine:'Основной движок',studio:'Телефонная Studio',browser:'Браузерная трубка'};
  const modes={off:'Выключено',observe:'Наблюдение',active:'Применение'};
  const features={plan:'Готовить вопросы плана',partial:'Распознавать речь по частям',
    text:'Готовить ответ в Qwen',audio:'Синтезировать ответ в Piper',adaptive:'Определять конец фразы адаптивно'};
  const caps={partial:'Поток речи',qwen:'Qwen',piper:'Piper'};
  const button=(act,label,css='')=>`<button type="button" class="btn ${css}" data-speed-${act}>${label}</button>`;
  const entry=()=>S.tree?.studio?.public_demo?'':button('open','Ускорение речи');
  const boxFor=(key,label,value)=>`<label class="check"><input type="checkbox" name="${key}" ${value?'checked':''}>${label}</label>`;
  function channel(key,data){
    const live=data.effective[key], requested=data.channels[key];
    const c=data.counters?.[key]||{};
    return `<section data-speed-channel="${key}">
      <h3>${names[key]}</h3>
      <div class="speed-cap">${Object.entries(caps).map(([field,label])=>
        pill(label+(data.capabilities[key][field]?' · есть':' · нет'),data.capabilities[key][field]?'green':'')).join('')}</div>
      ${select('Режим','mode',Object.entries(modes),requested.mode)}
      <div class="speed-flags">${Object.entries(features).map(([f,label])=>boxFor(f,label,requested[f])).join('')}</div>
      <div class="speed-now" data-speed-mode="${live.mode}"><b>Сейчас · ${modes[live.mode]}</b>
        ${live.enabled?`<ul>${Object.entries(features).filter(([k])=>live[k]).map(([,label])=>`<li>${label}</li>`).join('')}</ul>`:''}
        ${live.reasons.map(reason=>`<p>${esc(reason)}</p>`).join('')}</div>
      ${c.safety_stop?'<p role="alert">Ускорение отключалось из-за ошибки воспроизведения. Перед включением проверьте канал.</p>':''}
      ${Object.keys(c).length?`<details><summary>Диагностика процесса</summary>
      <p>Обычный ответ · ${c.regular||0}. Вопросы карты · ${c.map||0}. Ранний текст · ${c.early_text||0}. Ранний звук · ${c.semantic_audio||0}.</p>
      <p>Промахи · ${c.miss||0}. Отмены · ${c.candidate_discarded||0}. Воспроизведено полностью · ${c.playback_done||0}.</p>
      <p>Счётчики очищаются при перезапуске и после часа без событий.</p></details>`:''}
    </section>`;
  }
  async function open(){
    const campaignView=S.c;
    if(!campaignView||S.tree.studio?.public_demo)return;
    const url=campaign('/speed');
    let data=await api(url);
    if(campaignView!==S.c)return;
    function draw(message=''){
      dialog('Ускорение речи · '+campaignView.name,`<div class="speed-panel">
        <div class="speed-top">${boxFor('enabled','Разрешить ускорение в кампании',data.enabled)}
          ${button('stop','Отключить сейчас')}</div>
        <p class="hint">В наблюдении расчёты выполняются локально. Абонент слышит обычный ответ. Применение разрешает использовать проверенные заготовки после окончания речи.</p>
        <p class="hint">Для раннего текста нужны промежуточные реплики и Qwen. Для раннего звука нужен ещё и Piper. Вопросы плана и границу фразы можно включить отдельно.</p>
        <div role="status" class="speed-status">${esc(message)}</div>
        <div class="speed-grid">${Object.keys(names).map(k=>channel(k,data)).join('')}</div>
        <p class="hint">Изменения вступают в силу после сохранения. Немедленное отключение сбрасывает ускорение всех трёх каналов, сохраняя диалог и настройки DeepSeek.</p>
        <div class="actions">${button('save','Сохранить настройки','main')}${button('reload','Перечитать')}</div>
      </div>`,null,null,'speed-sheet');
      const panel=modal.querySelector('.speed-panel');
      panel.oninput=()=>{panel.querySelector('[role=status]').textContent='Есть несохранённые изменения. Блоки «Сейчас» показывают действующие настройки.';};
      panel.onclick=e=>{
        const el=e.target.closest('button');
        if(!el||campaignView!==S.c)return;
        task(async()=>{
          let message='';
          if(el.hasAttribute('data-speed-stop')){
            data=await api(url,'POST',{disable:true});
            message='Ускорение отключено во всех каналах.';
          }else if(el.hasAttribute('data-speed-save')){
            const channels={};
            for(const section of panel.querySelectorAll('[data-speed-channel]')){
              const row={mode:section.querySelector('select').value};
              for(const input of section.querySelectorAll('input'))row[input.name]=input.checked;
              channels[section.dataset.speedChannel]=row;
            }
            data=await api(url,'POST',{enabled:panel.querySelector('[name=enabled]').checked,revision:data.revision,channels});
            message='Настройки сохранены. Проверьте фактический режим каждого канала.';
          }else if(el.hasAttribute('data-speed-reload')){
            data=await api(url);message='Настройки обновлены.';
          }else return;
          if(modal.open&&panel.isConnected&&campaignView===S.c)draw(message);
        });
      };
    }
    draw();
  }
  document.addEventListener('click',e=>{if(e.target.closest('[data-speed-open]'))task(open);});
  return {entry};
})();
