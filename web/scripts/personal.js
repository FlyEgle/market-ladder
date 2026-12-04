const personalView = {id:'', timer:null, busy:false, acknowledged:false, painted:'', flowVersion:0, day:'', savedMarkup:'',
  credentials:{connected:false,model:'',credentialPersistence:null,remembered:false,hasSavedKey:false,credentialNotice:''},
  editingCredential:false, credentialBusy:false, credentialRevision:0, savedFeedback:new Map()};
const personalImpact = {positive:'正向线索',negative:'风险线索',mixed:'影响有分歧',unclear:'方向待核'};
const personalRelation = {direct:'直接关联',supply_chain:'产业链关联',peer:'同业传导',other:'其他关联'};
const personalArchive = {risk:'命中排雷规则 · 仅作研究',unmatched:'暂无对应行情 · 仅作研究',
  'name-mismatch':'名称与归档有差异 · 仅作研究'};
const personalStatus = $('personal-status');

function personalControls(report = {}) {
  const fields = ['connected','model','credentialPersistence','remembered','hasSavedKey','credentialNotice'];
  for (const key of fields) if (Object.hasOwn(report,key)) personalView.credentials[key]=report[key];
  if (Object.hasOwn(report,'remembered') && !Object.hasOwn(report,'hasSavedKey')) {
    personalView.credentials.hasSavedKey=report.remembered;
  }
  const {connected,model,credentialPersistence,remembered,hasSavedKey,credentialNotice}=personalView.credentials;
  const keychain=credentialPersistence==='keychain';
  const editing=personalView.editingCredential;
  const pending=personalView.credentialBusy || personalView.busy;
  $('personal-connection').textContent=(connected?'已连接 · '+model:'待连接')+
    (keychain && remembered?' · 已存入 macOS 钥匙串':'');
  $('personal-connect').hidden=Boolean(connected && !editing);
  $('personal-remember-option').hidden=!keychain;
  $('personal-keychain-hint').hidden=!keychain;
  $('personal-cancel-token').hidden=!(connected && editing);
  $('personal-credential-actions').hidden=!(keychain && (!editing && connected || hasSavedKey));
  $('personal-remember-current').hidden=!(connected && !editing && !remembered);
  $('personal-change-token').hidden=!(connected && !editing);
  $('personal-forget-token').hidden=!hasSavedKey;
  for (const id of ['personal-token','personal-connect-submit','personal-remember-token','personal-remember-current',
    'personal-change-token','personal-forget-token','personal-cancel-token']) $(id).disabled=pending;
  $('personal-submit').disabled=!connected || pending;
  const notice=$('personal-credential-notice');
  notice.textContent=credentialNotice || '';
  notice.hidden=!credentialNotice;
}

function personalSymbol(code) {
  return /^(60[0135]|688|00[0-3]|30[01])\d{3}$/.test(code) ? (code.startsWith('6')?'sh':'sz')+code : '';
}

function personalName(row, editable=false) {
  const edit = editable ? ' data-personal-code-field="code-'+esc(row.id)+'"' : '';
  return personalSymbol(row.code) ? '<button type="button" class="tname" data-personal-stock="'+esc(row.code)+
    '" data-personal-name="'+esc(row.name)+'"'+edit+'>'+esc(row.name)+'</button>' : '<strong>'+esc(row.name)+'</strong>';
}

function personalSavedKey(noteId, entry) {
  return noteId+':'+entry;
}

function personalWatchError(row) {
  if (!row || row.flow?.watch) return '';
  const distinct = Object.hasOwn(row.flow || {},'watchError');
  const error = distinct ? row.flow.watchError : row.watchError;
  return error || '';
}

function personalAction(note,row,action,label,pending) {
  return '<button type="button" class="reset'+(action==='watch'?' action-primary':'')+'" data-personal-action="'+action+
    '" data-personal-note="'+esc(note.id)+'" data-personal-entry="'+esc(row.entry)+'"'+(pending?' disabled':'')+'>'+label+'</button>';
}

function personalSavedCard(note) {
  return '<li class="personal-stock"><header><strong>'+esc(note.summary || '已核验的手动线索')+'</strong>'+
    '<small> '+esc([personalImpact[note.impact],catalystDateTime(note.approvedAt),...note.topics].filter(Boolean).join(' · '))+'</small></header>'+
    '<ul class="personal-saved-stocks">'+note.stocks.map(row=>{
      const flow=row.flow;
      const feedback=personalView.savedFeedback.get(personalSavedKey(note.id,row.entry));
      const watchError=personalWatchError(row);
      const message=feedback?.message || (watchError?'未加入今日盯盘 · '+watchError:'');
      const badges=flow ? (
        (flow.watch?'<span class="watch-tag" data-personal-flow="watch">🟢 已入今日盯盘</span>':'')+
        (flow.queue?'<span class="watch-tag" data-personal-flow="queue">🕒 已排入 '+esc(flow.queue)+' 催化池</span>':'')+
        (!flow.watch&&!flow.queue?'<span class="watch-tag" data-personal-flow="research">⚠️ 仅留档研究</span> '+
          esc(flow.reason===watchError?'':flow.reason):'')
      ) : esc(personalArchive[row.archiveStatus] || '');
      return '<li>'+personalName(row)+' <small>'+esc(row.code||'代码待核')+'</small>'+
        (row.reason?'<p>'+esc(row.reason)+'</p>':'')+'<p class="personal-flow">'+badges+'</p>'+
        (flow?'<div class="personal-actions">'+
          (flow.owned ? personalAction(note,row,'unwatch','移出今日盯盘',feedback?.pending) :
            !flow.watch && personalSymbol(row.code) ? personalAction(note,row,'watch','加入今日盯盘',feedback?.pending):'')+
          (flow.watch && !(flow.queue>personalView.day) ?
            personalAction(note,row,'queue','排入下一交易日催化池',feedback?.pending):'')+
          personalAction(note,row,'remove','移除记录',feedback?.pending)+'</div>'+
          '<p class="panel-note personal-action-feedback" role="status"'+(message?'':' hidden')+'>'+esc(message)+'</p>':'')+'</li>';
    }).join('')+'</ul></li>';
}

function personalOpenStock(event) {
  const button=event.target.closest('[data-personal-stock]');
  if (!button) return;
  const field=button.dataset.personalCodeField;
  const code=(field ? button.closest('li').querySelector('input[name="'+field+'"]')?.value : button.dataset.personalStock)
    ?.trim().normalize('NFKC');
  const symbol=personalSymbol(code);
  if (!symbol) {
    personalStatus.textContent='请核对六位沪深 A 股代码';
    return;
  }
  const day=personalView.day || catalystView.report?.day || data[0]?.date;
  if (day) openCatalystStock({symbol,name:button.dataset.personalName},day);
}

function personalStock(row) {
  return '<li class="personal-stock" data-state="'+(row.impact==='negative'?'risk':'pending')+'"><header>'+
    personalName(row,true)+' <small>'+esc(row.code||'代码待核')+
    '</small> <span class="watch-tag">'+esc(personalRelation[row.relationship]||personalRelation.other)+'</span> '+
    '<span class="watch-tag">'+esc(personalImpact[row.impact]||personalImpact.unclear)+'</span></header>'+
    (row.reason?'<p>推荐理由 '+esc(row.reason)+'</p>':'')+
    (row.verify?'<p class="panel-note">核验要点 '+esc(row.verify)+'</p>':'')+
    '<div class="personal-actions"><label><input type="checkbox" name="recommendation" value="'+esc(row.id)+'"> 我已核验</label>'+
    '<label>核验代码 <input type="text" inputmode="numeric" maxlength="6" class="personal-code" name="code-'+esc(row.id)+
    '" value="'+esc(row.code)+'" placeholder="可留空" aria-label="'+esc(row.name+' 核验代码')+'"></label></div></li>';
}

function paintPersonal(report) {
  const onOldService = report.workflow !== 'model-first';
  if (onOldService) {
    personalControls({connected:false,credentialPersistence:null,remembered:false,credentialNotice:''});
    $('personal-connect').hidden = true;
    $('personal-live-link').hidden = location.port !== '8766';
    personalStatus.textContent = '当前窗口仍运行旧版服务，请打开已更新的工作台使用推荐。';
    return;
  }
  $('personal-live-link').hidden = true;
  if (!personalView.credentialBusy) personalControls({credentialPersistence:null,remembered:false,credentialNotice:'',...report});
  personalView.flowVersion=report.flowVersion || 0;
  if (personalView.day && personalView.day!==report.day) personalView.savedFeedback.clear();
  personalView.day=report.day || '';
  const saved=report.saved || [];
  $('personal-saved-panel').hidden=!saved.length;
  $('personal-saved-count').textContent=saved.length?' · '+saved.length+' 条':'';
  const markup=saved.map(personalSavedCard).join('');
  if (markup!==personalView.savedMarkup) {
    $('personal-saved').innerHTML=markup;
    personalView.savedMarkup=markup;
  }
  const job=report.job;
  if (personalView.acknowledged || !job) return;
  if (job.state==='running') {
    $('personal-research').open=true;
    personalStatus.textContent='DeepSeek 正在判断事件影响并推荐标的…';
    return;
  }
  personalView.busy=false;
  personalControls();
  if (job.state==='error') {
    personalStatus.textContent=job.error;
    return;
  }
  if (personalView.painted === job.id) return;
  personalView.painted = job.id;
  $('personal-research').open=true;
  const result=job.result;
  personalStatus.textContent='DeepSeek 推荐 '+result.stocks.length+' 只 · 待你核验';
  const actions=personalView.flowVersion>=2 ?
    '<button class="reset action-primary" type="submit" value="watch">加入今日盯盘（短线精灵）</button>'+
    '<button class="reset" type="submit" value="catalyst">排入盘前催化池</button>'+
    '<small>09:20 前排入今日，之后排入下一交易日。请先核验并勾选标的。</small>' :
    '<button class="reset" type="submit">保存已核验标的</button><small>满足准入条件的已核验标的可以参与影子池。</small>';
  $('personal-results').innerHTML='<p><strong>'+esc(personalImpact[result.impact])+'</strong> '+esc(result.summary)+'</p>'+
    (result.check?'<p class="panel-note">共同核验要点 '+esc(result.check)+'</p>':'')+
    (result.stocks.length?'<form id="personal-confirm"><ul class="personal-stocks">'+result.stocks.map(personalStock).join('')+
      '</ul><div class="personal-actions">'+actions+'</div></form>':
      '<p class="panel-note">DeepSeek 本次没有给出明确关联的标的。</p>');
}

async function loadPersonal() {
  clearTimeout(personalView.timer);
  try {
    const query=personalView.id?'?'+new URLSearchParams({job:personalView.id}):'';
    const revision=personalView.credentialRevision;
    const report=await workbenchRequest('/catalyst-personal'+query);
    if (revision!==personalView.credentialRevision) return;
    paintPersonal(report);
    if (report.job?.state==='running') personalView.timer=setTimeout(loadPersonal,1400);
    else if (!report.job && personalView.busy) {
      personalView.busy=false;
      personalControls();
      personalStatus.textContent='本次研判预览已失效，可重新提交。';
    } else if (typeof wb!=='undefined' && wb.page==='catalyst' && $('personal-research').open) {
      personalView.timer=setTimeout(loadPersonal,12000);
    }
  } catch (error) {
    personalStatus.textContent=error.message;
    if (personalView.busy) personalView.timer=setTimeout(loadPersonal,2400);
  }
}

$('personal-research').addEventListener('toggle',()=>{
  if ($('personal-research').open && served && !personalView.busy) loadPersonal();
});
async function updatePersonalCredentials(route, payload, waiting, success) {
  if (personalView.credentialBusy || personalView.busy) return;
  personalView.credentialBusy=true;
  personalView.credentialRevision++;
  personalControls();
  personalStatus.textContent=waiting;
  try {
    const result=await workbenchRequest(route,payload,30000);
    personalView.editingCredential=false;
    personalControls({credentialNotice:'',...result});
    personalStatus.textContent=success(result);
  } catch (error) {
    personalStatus.textContent=error.message;
  } finally {
    personalView.credentialBusy=false;
    personalView.credentialRevision++;
    personalControls();
    await loadPersonal();
  }
}

$('personal-connect').addEventListener('submit',async event=>{
  event.preventDefault();
  const input=$('personal-token');
  const token=input.value.trim();
  if (!token) return;
  input.value='';
  const remember=personalView.credentials.credentialPersistence==='keychain' ?
    {remember:$('personal-remember-token').checked} : {};
  await updatePersonalCredentials('/deepseek-connect',{token,...remember},'正在验证 DeepSeek 密钥…',
    result=>result.remembered?'已连接，密钥已存入 macOS 钥匙串。':'连接成功，可以提交消息。');
});
$('personal-remember-current').addEventListener('click',()=>updatePersonalCredentials(
  '/deepseek-connect',{remember:true},'正在将密钥存入 macOS 钥匙串…',
  result=>result.remembered?'密钥已存入 macOS 钥匙串。':'当前连接可用，密钥保存状态待核。'));
$('personal-change-token').addEventListener('click',()=>{
  personalView.editingCredential=true;
  personalControls();
  $('personal-token').focus();
});
$('personal-cancel-token').addEventListener('click',()=>{
  personalView.editingCredential=false;
  $('personal-token').value='';
  personalControls();
  $('personal-change-token').focus();
});
$('personal-forget-token').addEventListener('click',()=>updatePersonalCredentials(
  '/deepseek-forget',{},'正在从 macOS 钥匙串移除密钥…',()=> '已忘记密钥。'));
$('personal-message').addEventListener('submit',async event=>{
  event.preventDefault();
  if (!personalView.credentials.connected || personalView.busy || personalView.credentialBusy) return;
  const text=$('personal-text').value.trim();
  if (text.length<2) {
    personalStatus.textContent='请输入至少 2 字的消息。';
    return;
  }
  personalView.busy=true;
  personalView.acknowledged=false;
  personalView.painted='';
  personalControls();
  $('personal-results').innerHTML='';
  personalStatus.textContent='正在提交给 DeepSeek…';
  try {
    const job=await workbenchRequest('/catalyst-personal',{text});
    personalView.id=job.id;
    await loadPersonal();
  } catch(error) {
    personalView.busy=false;
    personalControls();
    personalStatus.textContent=error.message;
  }
});
$('personal-results').addEventListener('submit',async event=>{
  event.preventDefault();
  const form=event.target, button=event.submitter || form.querySelector('button[type="submit"]');
  const intent=personalView.flowVersion>=2 ? button.value || 'watch' : '';
  const selected=[...form.querySelectorAll('input[name="recommendation"]:checked')].map(input=>{
    const id=Number(input.value);
    return {id,code:(form.querySelector('input[name="code-'+id+'"]')?.value||'').trim().normalize('NFKC')};
  });
  if (!selected.length) {
    personalStatus.textContent='请勾选你已核验的标的。';
    return;
  }
  if (selected.some(row=>row.code && !/^[0-9]{6}$/.test(row.code))) {
    personalStatus.textContent='核验代码应为六位数字，未知时可以留空。';
    return;
  }
  button.disabled=true;
  personalStatus.textContent='正在保存核验结果…';
  try {
    const saved=await workbenchRequest('/catalyst-personal-confirm',{id:personalView.id,selected,...(intent?{intent}:{})},35000);
    if (intent) {
      const chosen=new Set(selected.map(row=>row.id));
      const changed=saved.stocks.filter(row=>chosen.has(row.entry));
      const admitted=changed.filter(row=>intent==='watch'?row.flow?.watch:row.flow?.queue).length;
      personalStatus.textContent=admitted ? (intent==='watch'?'已入今日盯盘 '+admitted+' 只': '已排入 '+saved.targetDay+' 催化池 '+admitted+' 只')+
        (admitted<changed.length?'，其余已留档':'') : '已留档，请查看各标的未入池原因';
      $('personal-saved-panel').open=true;
      if (intent==='catalyst' && admitted && saved.targetDay) catalystView.day=saved.targetDay;
    } else {
      personalView.acknowledged=true;
      personalStatus.textContent=saved.targetDay?'已保存 '+saved.stocks.length+' 只已核验标的 · 参考交易日 '+saved.targetDay:
        '已保存为研究记录 · 下一交易日待核验';
      $('personal-text').value='';
    }
    await loadPersonal();
    loadCatalyst();
  } catch(error) {
    personalStatus.textContent=error.message;
  } finally {
    button.disabled=false;
  }
});

$('personal-results').addEventListener('click',personalOpenStock);
$('personal-saved').addEventListener('click',async event=>{
  personalOpenStock(event);
  const button=event.target.closest('[data-personal-action]');
  if (!button) return;
  const {personalNote:id,personalEntry:entry,personalAction:action}=button.dataset;
  const key=personalSavedKey(id,entry);
  if (personalView.savedFeedback.get(key)?.pending) return;
  const entryRow=button.closest('li');
  const setFeedback=(message,pending=false)=>{
    personalView.savedFeedback.set(key,{message,pending});
    const status=entryRow?.querySelector('.personal-action-feedback');
    if (status) {
      status.hidden=!message;
      status.textContent=message;
    }
    for (const control of entryRow?.querySelectorAll('[data-personal-action]') || [button]) control.disabled=pending;
  };
  setFeedback(action==='watch'?'正在加入今日盯盘…':action==='queue'?'正在排入下一交易日催化池…':'正在移除…',true);
  try {
    const saved=await workbenchRequest('/catalyst-personal-action',{id,entry:Number(entry),action},action==='queue'?35000:12000);
    const row=saved.stocks.find(row=>row.entry===Number(entry));
    const message=action==='watch' ? (row?.flow?.watch?'已入今日盯盘':
      '未加入今日盯盘 · '+(personalWatchError(row) || row?.flow?.reason || '请稍后重试')):
      action==='queue'?'已排入 '+row.flow.queue+' 催化池':action==='unwatch'?'已移除研判盯盘标记':'已移除该研判记录';
    if (action==='queue') catalystView.day=row.flow.queue;
    setFeedback(message);
    personalStatus.textContent=message;
    if (action!=='watch' || row?.flow?.watch || personalWatchError(row)) personalView.savedFeedback.delete(key);
    await loadPersonal();
    loadCatalyst();
  } catch(error) {
    setFeedback(error.message);
    personalStatus.textContent=error.message;
  }
});
