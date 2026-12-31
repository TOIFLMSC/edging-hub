import {el} from './editor.js';
import {civetAlgorithmNames} from './civet-calibration.js';

const labels={edge:'Edge',ruin:'Ruin',full:'Full'};
const choices=[['','Без отметки'],['ruin','Ruin'],['full','Full'],['none','Исхода не было']];

export function civetJournal(game, api, {incomplete=false}={}) {
  const root=el('section',undefined,'section');
  root.hidden=true;
  const path='civet/recordings/'+game;
  function render(meta) {
    root.hidden=false;
    const name=meta.mode==='service'?'Сервисная сессия Civet':'Запись Civet';
    const heading=el('h2',name), state=el('p',incomplete || meta.status==='incomplete'?'Неполная запись':'Запись завершена');
    const download=el('a','Скачать JSONL');
    download.href='/api/'+path+'/export';
    const remove=el('button','Удалить запись Civet');
    remove.type='button';
    const error=el('small');
    remove.onclick=async()=>{
      if (!window.confirm('Удалить запись давления и разметку этой сессии?')) return;
      remove.disabled=true;
      try {
        await api(path,'DELETE',{});
        root.remove();
      } catch (err) {
        error.textContent=err.message;
        remove.disabled=false;
      }
    };
    const actions=el('div',undefined,'actions');
    actions.append(download,remove);
    root.append(heading,state,actions,error);
    async function loadReport() {
      const report=await api('civet/calibration/recommendation/'+game);
      if (!report || !root.isConnected) return;
      if (report.status==='pending') {
        setTimeout(()=>{if (root.isConnected) loadReport().catch(err=>{error.textContent=err.message;});},400);
        return;
      }
      const section=el('div',undefined,'section');
      section.append(el('h3','Пересчёт Civet'),el('p',report.reason));
      if (report.metrics) {
        for (const [variant,result] of Object.entries(report.metrics)) {
          section.append(el('p',civetAlgorithmNames[variant]+
            ' · вовремя '+result.timely+' · пропуски '+result.miss+' · ложные '+result.false));
        }
      }
      if (report.proposed_id) {
        const use=el('button','Применить для новых сессий');
        use.type='button';
        use.onclick=async()=>{
          use.disabled=true;
          try {
            await api('civet/calibration/apply','POST',{profile_id:report.proposed_id});
            use.textContent='Применено для следующих сессий';
          } catch (err) {error.textContent=err.message;use.disabled=false;}
        };
        section.append(use);
      }
      root.append(section);
    }
    loadReport().catch(err=>{if (err.status!==404) error.textContent=err.message;});
    const episodes=el('details',undefined,'section');
    episodes.append(el('summary','Уточнить фактический исход'));
    episodes.addEventListener('toggle',async()=>{
      if (!episodes.open || episodes.dataset.loaded) return;
      try {
        const items=await api(path+'/episodes');
        episodes.dataset.loaded='true';
        if (!items.length) episodes.append(el('p','В записи пока нет эпизодов для разметки.'));
        for (const item of items) {
          const label=el('label',undefined,'field'), select=el('select');
          const onsetLabel=el('label',undefined,'field'), onset=el('input');
          const save=el('button','Сохранить исход');
          save.type='button';
          Object.assign(onset,{type:'number',min:'0',step:'0.1',value:item.annotation?.onset_seconds ?? ''});
          const title=labels[item.event]+' · '+item.time.toLocaleString('ru',{maximumFractionDigits:1})+' с';
          select.replaceChildren(...choices.map(([value,display])=>new Option(display,value)));
          select.options[0].disabled=true;
          select.value=item.annotation?.outcome ?? '';
          function updateFields() {
            onset.disabled=!select.value || select.value==='none';
            save.disabled=!select.value;
          }
          updateFields();
          select.onchange=updateFields;
          save.onclick=async()=>{
            if (!onset.reportValidity()) return;
            const seconds=onset.disabled || onset.value==='' ? null : Number(onset.value);
            select.disabled=onset.disabled=save.disabled=true;
            try {
              await api(path+'/episodes/'+item.id,'POST',{outcome:select.value,onset_seconds:seconds});
              if (seconds===null) onset.value='';
              error.textContent='';
            } catch (err) {
              error.textContent=err.message;
            } finally {
              select.disabled=false;
              updateFields();
            }
          };
          label.append(el('span',title),select);
          onsetLabel.append(el('span','Примерное начало от старта записи, с'),onset);
          episodes.append(label,onsetLabel,save);
        }
      } catch (err) {error.textContent=err.message;}
    });
    root.append(episodes);
  }
  api(path).then(render).catch(err=>{
    if (err.status!==404) {
      root.hidden=false;
      root.append(el('p',err.message));
    }
  });
  return root;
}
