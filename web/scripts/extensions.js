// Loaded when a local-workbench feature is first opened.
let replayTask, settingsReady = false, rules = [], editName = null, log, lastHealth, logRevision = 0, previewRevision = 0;
let $, esc, request, industryName;
const missing = '·';
const percent = value => Number.isFinite(value) ? value.toFixed(2) + '%' : missing;
const mib = value => (value / 1048576).toFixed(1) + ' MiB';
const button = (id,label) => '<button type="button" class="reset" id="'+id+'">'+label+'</button>';
function table(headers,rows) {
  if (!rows.length) return '<p class="panel-note">尚无符合条件的记录</p>';
  return '<div class="ops-table"><table><thead><tr>'+headers.map(h=>'<th scope="col">'+h+'</th>').join('')+'</tr></thead><tbody>'+
    rows.map(row=>'<tr>'+row.map(cell=>'<td>'+cell+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
}
function renderReplay(report, tab) {
  const buttons = ['观察池角色 T+1 表现','承接确认板块 T+1 / T+3 / T+5'].map((label,i)=>
    '<button type="button" class="reset" data-replay-tab="'+i+'" aria-pressed="'+(tab===i)+'">'+label+'</button>').join('');
  let contents;
  if (tab===0) {
    contents=table(['角色','有效 / 入池样本','平均涨跌','平均超额','开盘溢价','日内可买收益','一字不可买','收红胜率','大面率','涨停率'],
      report.roles.map(r=>[esc(r.role),r.covered+' / '+r.samples,...[r.change,r.excess,r.openPremium,r.tradableReturn].map(percent),String(r.unbuyableCount??0),...[r.winRate,r.lossRate,r.limitRate].map(percent)]));
    contents+=report.daily.map(day=>'<details><summary>'+esc(day.day)+' · '+day.covered+'/'+day.samples+' 只有行情 · 平均 '+percent(day.change)+' · 超额 '+percent(day.excess)+' · 开盘溢价 '+percent(day.openPremium)+' · 日内可买收益 '+percent(day.tradableReturn)+' · 一字 '+(day.unbuyableCount??0)+' 只</summary>'+
      '<p class="panel-note">市场中位数 '+percent(day.marketMedian)+' · 收红 '+percent(day.winRate)+' · 大面 '+percent(day.lossRate)+' · 涨停 '+percent(day.limitRate)+'</p>'+
      table(['个股','角色','涨跌','超额','开盘溢价','日内可买收益','收盘涨停'],day.stocks.map(s=>[esc(s.name)+' '+esc(s.symbol),esc(s.role),percent(s.change),percent(s.excess),percent(s.openPremium),s.unbuyable?'一字不可买':percent(s.tradableReturn),s.limitUp==null?missing:s.limitUp?'是':'否']))+'</details>').join('');
  } else {
    const periods=[1,3,5];
    contents='<p>'+periods.map(n=>{const r=report.horizons[n];return r.samples?'T+'+n+' · '+r.samples+' 组 · 平均超额 '+percent(r.excess)+' · 跑赢率 '+percent(r.winRate):'T+'+n+' · 暂无可结算样本';}).join('　')+'</p>'+
      table(['确立日','板块','当日冻结核心股',...periods.map(n=>'T+'+n+' 收益 / 超额')],report.signals.map(s=>[esc(s.day),esc(s.key?.startsWith('industry:')?industryName(s.name):s.name),
        s.members.map(m=>esc(m.name)+' '+esc(m.symbol.slice(2))).join('、'),...periods.map(n=>{const h=s.horizons[n];return h.remaining?'待满 '+n+' 日':h.return==null?'· 覆盖 '+h.covered+'/'+s.members.length:percent(h.return)+' / '+percent(h.excess);})]));
  }
  return '<div class="ops-tools">'+buttons+'</div><p class="panel-note">截至 '+esc(report.through||'暂无归档')+' · 近 '+report.days+' 个归档交易日</p>'+contents;
}
async function loadReplay() {
  const node=$('strategy-result');
  node.textContent='正在读取本地归档…';
  if (!replayTask) replayTask=request('/strategy-replay').catch(error=>{replayTask=null;throw error;});
  const data=await replayTask;
  node.innerHTML=renderReplay(data,0);
  node.onclick=event=>{const tab=event.target.closest('[data-replay-tab]');if(tab)node.innerHTML=renderReplay(data,Number(tab.dataset.replayTab));};
}
const stateLabels={pending:'待发送',sent:'已发送',preview:'仅预览',retry:'等待重试',sending:'发送中',unconfirmed:'结果未确认',rejected:'被拒绝',
  expired:'已过期',oversize:'超过大小限制',retry_exhausted:'重试耗尽',destination_changed:'目的群已变更',unknown:'未知'};
const failed=new Set(['unconfirmed','rejected','expired','oversize','retry_exhausted','destination_changed']);
const stateText=value=>stateLabels[value]||'暂无回执';
function counts(map) {return Object.entries(map).map(([s,n])=>stateText(s)+' '+n).join(' · ')||'暂无投递';}
function receiptText(state, receipt) {
  const label=stateText(state);
  if(!receipt)return label+(['rejected','unconfirmed'].includes(state)?'<br><small>旧回执未记录具体原因</small>':'');
  const detail=[receipt.time,'第 '+receipt.attempt+' 次',receipt.reason,receipt.http!=null?'HTTP '+receipt.http:'',
    receipt.code!=null?'飞书码 '+receipt.code:'',state!=='sent'&&receipt.requestId?'请求编号 '+receipt.requestId:''].filter(Boolean).join(' · ');
  return label+'<br><small>'+esc(detail)+'</small>';
}
function logHTML(report, filter) {
  const rows=report.cards.filter(c=>filter==='all'||(filter==='sent'?[c.state,c.groupState].includes('sent'):[c.state,c.groupState].some(v=>failed.has(v))));
  return '<p>主群 '+esc(counts(report.counts))+'　｜　附加群 '+esc(report.group.configured?counts(report.group.counts):'未配置')+'</p>'+
    table(['时间','卡片','首行摘要','主群','附加群'],rows.map(c=>[esc(c.time),esc(c.title),esc((c.preview||'').replace(/\*\*(.+?)\*\*/g,'$1')),receiptText(c.state,c.primaryReceipt),receiptText(c.groupState,c.groupReceipt)]));
}
function healthHTML(h) {
  const {radar:r,sprite:s,catalyst:c,feishu:f,storage:d}=h;
  const tiles=[
    ['涨停雷达',r.source==='通达信'&&!r.cooldown?'ok':r.day?'warn':'none',[
      r.day,r.status,r.source,r.engine,r.node,r.retryIn?'主源重连 '+r.retryIn+' 秒':'',
      r.updated?('更新 '+(typeof r.updated==='number'?new Date(r.updated*1000).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):r.updated)):'',
      r.cooldown?'东财冷却 '+r.cooldown+' 秒':''].filter(Boolean).join(' · ')],
    ['短线精灵',s.total&&s.covered===s.total?'ok':'warn',[s.phase,s.priority,'报价覆盖 '+(s.covered??0)+'/'+s.total,s.latency==null?'':'延迟 '+s.latency+' ms'].filter(Boolean).join(' · ')],
    ['盘前催化',c.ifind==='ok'&&c.deepseekConnected?'ok':c.deepseekConnected||c.ifind==='configured'?'warn':'none',
      'iFinD '+({connected:'已连接',ok:'已连接',configured:'已配置待验证',locked:'钥匙串已锁定',missing:'未配置',auth_required:'授权失效',permission_denied:'权限不足',rate_limited:'限流中',unavailable:'暂不可用'}[c.ifind]||c.ifind||'未配置')+' · DeepSeek '+(c.deepseekConnected?'已连接':'未连接')+' · 下次扫描 '+(c.nextScan?.at?.slice(5,16).replace('T',' ')||'未调度')],
    ['飞书',f.enabled&&f.configured?'ok':f.configured?'warn':'none','主群 '+(f.configured?(f.enabled?'实发':'预览'):'未配置')+' · 附加群 '+(f.group.configured?'已配置':'未配置')],
    ['本地存储','ok','数据库 '+mib(d.bytes)+' · WAL '+mib(d.walBytes)+' · 最近维护 '+(d.lastMaintenance||'暂无')]
  ];
  return '<section class="ops-card"><h2>系统健康与存储维护</h2><div class="ops-grid">'+tiles.map(([label,status,detail])=>
    '<div class="ops-metric" data-status="'+status+'"><b>'+label+'</b><small>'+esc(detail||'暂无记录')+'</small></div>').join('')+'</div>'+
    '<details><summary>核心表记录数与覆盖天数</summary>'+table(['数据表','记录数','天数'],Object.entries(d.tables).map(([k,v])=>[esc(k),v.rows,v.days]))+'</details>'+
    '<div class="ops-tools">'+button('ops-refresh','更新状态')+'<button type="button" class="reset" id="ops-maintain" '+(h.canMaintain?'':'disabled')+'>执行盘后维护清理</button>'+
    '<span class="panel-note">北京时间 15:00 后开放，每日一次</span></div><p id="ops-maintained" role="status"></p></section>';
}
async function health() {
  lastHealth=await request('/system-health');
  $('ops-health').innerHTML=healthHTML(lastHealth);
  $('ops-refresh').onclick=()=>health().catch(error=>$('ops-maintained').textContent=error.message);
  $('ops-maintain').onclick=async event=>{
    event.currentTarget.disabled=true;
    try {
      const result=await request('/maintain',{},120000);
      await health();
      $('ops-maintained').textContent=result.counts.skipped||('维护完成 · '+Object.entries(result.counts).map(([k,v])=>k+' '+v).join('，')+' · '+mib(result.storage.bytes));
    } catch(error){$('ops-maintained').textContent=error.message;$('ops-maintain').disabled=!lastHealth.canMaintain;}
  };
}
function settingsHTML() {
  return '<details id="ops-log" class="ops-card"><summary>当日飞书发送日志</summary><div class="ops-tools"><label>日期 <input type="date" id="ops-log-day"></label><label>状态 <select id="ops-filter"><option value="all">全部</option><option value="sent">已发送</option><option value="failed">失败或过期</option></select></label>'+
    button('ops-log-refresh','更新日志')+'</div><div id="ops-log-rows" aria-live="polite"></div></details>'+
    '<section class="ops-card"><h2>自定义排除名单</h2><form id="ops-ex-form" class="ops-form"><label>证券代码<input id="ops-code" required pattern="[0-9]{6}" maxlength="6" placeholder="六位代码"></label><button class="reset">添加</button></form><p id="ops-ex-msg" role="status"></p><div id="ops-ex" class="ops-chips"></div></section>'+
    '<section class="ops-card"><h2>自定义产业链簇</h2><p class="panel-note">按最近归档预览。配置在下次盘后刷新或轮动重算时生效。</p><div id="ops-rules"></div><form class="ops-form" id="ops-rule-form">'+
    '<label>名称<input required maxlength="80" id="ops-name"></label><label>关键词<input id="ops-words" placeholder="多个用逗号分隔"></label><label>核心代码<input id="ops-symbols" placeholder="六位代码，用逗号分隔"></label><button class="reset action-primary">保存产业簇</button>'+
    button('ops-new','新建')+'</form><p class="ops-feedback" id="ops-preview" role="status"></p>'+
    '<section class="direction-panel" aria-labelledby="ops-direction-title"><h3 id="ops-direction-title">未归类新主线</h3><div id="ops-directions"></div></section></section>';
}
function showExcluded(result) {
  $('ops-ex').innerHTML=result.stocks.map(s=>'<button type="button" class="reset" data-remove="'+esc(s.code)+'" aria-label="移出 '+esc(s.code)+'">'+esc(s.name||'')+' '+esc(s.code)+' ×</button>').join('')||'名单为空';
}
function showRules(result) {
  rules=result.clusters;
  $('ops-rules').innerHTML=table(['名称','关键词','核心代码','有效成分','操作'],rules.map((r,i)=>[esc(r.name),esc(r.keywords.join('、')),esc(r.symbols.join('、')),r.matched,
    '<button type="button" class="reset" data-edit="'+i+'">编辑</button> <button type="button" class="reset" data-delete="'+i+'">删除</button>']));
}
function edit(rule) {
  editName=rule?.name||null;
  $('ops-name').value=editName||'';
  $('ops-words').value=rule?.keywords.join('，')||'';
  $('ops-symbols').value=rule?.symbols.join('，')||'';
  ++previewRevision;
  $('ops-preview').textContent=rule?'最近归档匹配 '+rule.matched+' 只':'';
}
function ruleBody(action) {
  const split=value=>value.split(/[,，、;；\s]+/u).filter(Boolean);
  return {action,name:$('ops-name').value.trim(),keywords:split($('ops-words').value),symbols:split($('ops-symbols').value),...(editName?{originalName:editName}:{})};
}
async function readLogs() {
  const version=++logRevision, day=$('ops-log-day').value;
  try {
    const params=[];
    if(day)params.push('day='+encodeURIComponent(day));
    const filter=$('ops-filter').value;
    if(filter==='failed'||filter==='sent')params.push('state='+filter);
    const result=await request('/feishu-cards'+(params.length?'?'+params.join('&'):''));
    if(version!==logRevision)return;
    log=result;
    $('ops-log-day').value=log.day;
    $('ops-log-rows').innerHTML=logHTML(log,$('ops-filter').value);
  } catch(error){if(version===logRevision)$('ops-log-rows').textContent=error.message;}
}
function wireSettings() {
  $('ops-settings').innerHTML=settingsHTML();
  $('ops-log').ontoggle=()=>{if($('ops-log').open)readLogs();};
  $('ops-log-refresh').onclick=readLogs;
  $('ops-log-day').onchange=readLogs;
  $('ops-filter').onchange=readLogs;
  async function exclude(action,code) {
    try {showExcluded(await request('/excluded-stocks',{action,code}));$('ops-ex-msg').textContent=(action==='add'?'已排除 ':'已移出 ')+code;$('ops-code').value='';
      showRules(await request('/custom-clusters'));}
    catch(error){$('ops-ex-msg').textContent=error.message;}
  }
  $('ops-ex-form').onsubmit=e=>{e.preventDefault();return exclude('add',$('ops-code').value.trim());};
  $('ops-ex').onclick=e=>{const b=e.target.closest('[data-remove]');if(b)return exclude('remove',b.dataset.remove);};
  $('ops-new').onclick=()=>edit(null);
  $('ops-rules').onclick=async e=>{
    const b=e.target.closest('[data-edit],[data-delete]');if(!b)return;
    if(b.dataset.edit!==undefined){edit(rules[Number(b.dataset.edit)]);return;}
    try{showRules(await request('/custom-clusters',{action:'delete',name:rules[Number(b.dataset.delete)].name}));edit(null);}
    catch(error){$('ops-preview').textContent=error.message;}
  };
  let timer;
  $('ops-rule-form').oninput=()=>{
    clearTimeout(timer);const version=++previewRevision, body=ruleBody('preview');
    $('ops-preview').textContent='';
    if(!body.name)return;
    timer=setTimeout(async()=>{
      try {const r=await request('/custom-clusters',body);if(version===previewRevision)$('ops-preview').textContent='匹配 '+r.preview.matched+' 只 · '+(r.day||'尚无归档');}
      catch(error){if(version===previewRevision)$('ops-preview').textContent=error.message;}
    },300);
  };
  $('ops-rule-form').onsubmit=async e=>{
    e.preventDefault();
    try {const body=ruleBody('save');showRules(await request('/custom-clusters',body));edit(rules.find(r=>r.name===body.name));}
    catch(error){$('ops-preview').textContent=error.message;}
  };
}
function prefillDirection(proposal, day) {
  edit(null);
  $('ops-name').value = proposal.name;
  $('ops-words').value = proposal.keywords.join('，');
  $('ops-symbols').value = proposal.symbols.join('，');
  $('ops-rule-form').oninput();
  $('ops-preview').textContent = day+' 的线索已预填，核对后可保存。';
  $('ops-name').focus();
}

export async function mount(page, element, escape, api, cleanIndustry, research) {
  $=element;esc=escape;request=api;industryName=cleanIndustry;
  if(!document.getElementById('extension-style')){
    const link=document.createElement('link');link.id='extension-style';link.rel='stylesheet';link.href='/assets/extensions.css';document.head.appendChild(link);
  }
  if(page==='watch')return loadReplay();
  if(!settingsReady){wireSettings();settingsReady=true;}
  if(research){
    research.render($('ops-directions'), research.report, prefillDirection);
    if(research.draft) prefillDirection(research.draft.proposal, research.draft.day);
  }
  await Promise.all([health(),request('/excluded-stocks').then(showExcluded).catch(e=>$('ops-ex-msg').textContent=e.message),
    request('/custom-clusters').then(showRules).catch(e=>$('ops-preview').textContent=e.message)]);
}
