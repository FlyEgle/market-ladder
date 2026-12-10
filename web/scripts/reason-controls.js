// This module and its forms are served only by the local workbench.
let settingsGeneration=0, savePending=false, collectPending=false, importPending=false;
function mountImport({$,esc,request,frame,refresh,formatReviewTime}) {
  const session=frame(), host=$('reason-import'), text=$('reason-import-text'), status=$('reason-import-status');
  if (!session?.limitReasons?.allowManualImport || host.hidden) return;
  if (host.dataset.day!==session.date) {host.dataset.day=session.date;text.value='';status.textContent='';}
  const notes=session.limitReasons.manualNotes || [];
  $('reason-import-list').innerHTML=notes.length?'<ul>'+notes.map(note=>'<li><b>手工导入 · '+esc(note.sourceLabel)+'</b> '+
      [note.symbol,note.theme,note.reason,note.summary,note.stage,formatReviewTime(note.updatedAt)].filter(Boolean).map(esc).join(' · ')+'</li>').join('')+'</ul>':'';
  async function update(action) {
    if (importPending || !text.value.trim() && action==='save') return;
    if (action==='clear' && !window.confirm('清空 '+session.date+' 的全部手工复盘备注？')) return;
    importPending=true;
    const controls=$('reason-import-form').querySelectorAll('button');
    controls.forEach(e=>{e.disabled=true;});
    status.textContent='正在保存本机备注…';
    try {
      const result=await request('/manual-theme-notes',{day:session.date,action,...(action==='save'?{text:text.value}:{})});
      if (frame()?.date===session.date) {text.value='';status.textContent='已保存 · '+result.count+' 条备注';}
      await refresh();
    } catch(error) {if(frame()?.date===session.date)status.textContent=error.message;}
    finally {importPending=false;controls.forEach(e=>{e.disabled=false;});}
  }
  $('reason-import-form').onsubmit=event=>{event.preventDefault();return update('save');};
  $('reason-import-clear').onclick=()=>update('clear');
}
function mountSettings({$,esc,request,days,refresh,formatReviewTime}) {
  const generation=++settingsGeneration, status=$('hithink-status'), key=$('hithink-key'), form=$('hithink-form'),
    scan=$('reason-scan'), limit=$('reason-scan-days'), day=$('reason-scan-day'), progress=$('reason-scan-status');
  const current=()=>generation===settingsGeneration && !document.querySelector('#settings').hidden;
  const dates=days(), selected=day.value;
  day.innerHTML=dates.map(d=>'<option>'+esc(d)+'</option>').join('');
  day.value=dates.includes(selected)?selected:dates[0] || '';
  function showCredential(state) {
    status.textContent=(state.configured?'已配置 · ':'')+(state.message || state.state || '尚未配置');
    const save=form.querySelector('[value="save"]');
    if(save) save.disabled=state.canRemember===false;
  }
  async function showJob(job,track=false) {
    if (!current()) return;
    const active=job?.state==='running', dates=job?.days ?? [];
    scan.disabled=active || !day.value;
    const latest=dates.map(row=>typeof row==='string'?row:row.day+'（'+row.covered+' / '+row.total+' 只有原因）').join('、');
    progress.textContent=[job?.message || (job?.state==='idle'?'尚无采集任务':job?.state),job?.day,latest,
      job?.retryAt && '冷却至 '+formatReviewTime(job.retryAt)].filter(Boolean).join(' · ');
    if (active) {
      setTimeout(async()=>{
        if(!current())return;
        try{await showJob(await request('/reasons-collect'),true);}
        catch (error) {progress.textContent=error.message;scan.disabled=false;}
      },1500);
    } else if(track) {await refresh();}
  }
  async function credential(action,remember) {
    if(savePending)return;
    if(action==='clear' && !window.confirm('清除本机保存的扶摇密钥？'))return;
    savePending=true;
    const payload={action};
    if(action==='connect') {payload.remember=remember;if(key.value.trim())payload.key=key.value.trim();}
    key.value='';status.textContent='正在核验授权…';
    try {const result=await request('/hithink-key',payload,30000);if(current())showCredential(result);}
    catch(error){if(current()) status.textContent=error.message;}
    finally{savePending=false;}
  }
  form.onsubmit=event=>{event.preventDefault();return credential('connect',event.submitter?.value!=='verify');};
  $('hithink-clear').onclick=()=>credential('clear',false);
  scan.onclick=async()=>{
    if(collectPending || !day.value || !limit.reportValidity())return;
    const lookback=Number(limit.value);
    if(!Number.isSafeInteger(lookback) || lookback<=0){progress.textContent='请填写有效的回溯交易日数。';return;}
    collectPending=true;scan.disabled=true;
    try {await showJob(await request('/reasons-collect',{day:day.value,lookback}),true);}
    catch(error){if(current()){progress.textContent=error.message;scan.disabled=false;}}
    finally {collectPending=false;}
  };
  scan.disabled=true;
  request('/hithink-status').then(state=>{
    if(!current())return;
    showCredential(state);
    if(!limit.value)limit.value=state.lookbackTradingDays;
    return showJob(state.job);
  }).catch(error=>{if(current())status.textContent=error.message;});
}
export function mount(section,ctx) {
  if(section==='settings') mountSettings(ctx);
  else mountImport(ctx);
}
