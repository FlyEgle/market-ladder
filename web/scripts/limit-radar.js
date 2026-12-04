const radarView = {timer:null, play:null, generation:0, tape:[], key:''};
const radarClock = stamp => new Date(stamp*1000).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
const radarPercent = n => typeof n==='number' ? (n*100).toFixed(1)+'%' : '—';

function limitWarnings(metrics={}) {
  return {blow:metrics.blowRate>.4 ? '分歧拐点' : '', premium:metrics.premium<0 ? '情绪退潮' : ''};
}

function renderLimitMetrics(frame) {
  const m=frame?.metrics || {}, highest=m.highest || [];
  const warnings=limitWarnings(m);
  $('kpis').innerHTML=kpi('涨停 / 跌停',value(m.sealed)+' / '+value(m.down),'确认封板 / 跌停')+
    kpi('炸板率',radarPercent(m.blowRate),'当前炸板 '+value(m.broken)+' 只',{warning:warnings.blow})+
    kpi('昨涨停溢价',pct(m.premium),'均值 · 有效 '+value(m.premiumSamples)+' 只',
      {tone:m.premium>0 ? 'up' : m.premium<0 ? 'down' : '', warning:warnings.premium})+
    kpi('连板晋级率',radarPercent(m.promotion),'昨日涨停 '+value(m.previousCount)+' 只')+
    kpi('最高板状态',highest.length ? highest[0].level+' 板' : '—',highest.map(r=>r.name+' '+r.state).join('、'));
  $('capture').textContent=frame?.captured || '';
}

function radarStock(row) {
  return '<button type="button" class="tname" data-radar-stock="'+esc(row.symbol)+'">'+esc(row.name || row.symbol)+'</button>';
}

function renderLimitEvents(items) {
  $('limit-events').innerHTML=items.map(e=>'<li class="radar-entry"><time>'+esc(radarClock(e.stamp))+'</time>'+radarStock(e)+
    '<span class="radar-state" data-kind="'+esc(e.kind)+'">'+esc(e.kind)+'</span><small>'+esc(e.source)+'</small></li>').join('') || '<li>暂无状态变化</li>';
}

function renderLimitPanel(frame,live) {
  $('limit-panel').hidden=!live && !frame;
  if (!frame && !live) return;
  const events=frame?.events || [];
  const updated=frame?.updated;
  const stale=updated && Date.now()/1000-updated>45;
  const warnings=live && frame?.ready ? Object.values(limitWarnings(frame.metrics)).filter(Boolean) : [];
  $('limit-sentiment').textContent=warnings.join(' · ');
  $('limit-sentiment').hidden=!warnings.length;
  $('limit-status').textContent=live ? (!frame?.ready ? '等待当日雷达首轮采集' :
    (frame.status==='盘中采集' && !stale ? '实时' : frame.status==='盘中采集' ? '最近快照' : frame.status)+
    ' · 更新于 '+radarClock(updated)+' · 东财 '+Object.keys(frame.poolAt || {}).length+'/4 池'+
    (frame.status==='盘后补录' ? ' · 当日盘中实录缺失' : ' · 盘口覆盖 '+value(frame.coverage.quotes)+' / '+value(frame.coverage.expected))+
    (frame.metrics.delaySamples ? ' · 首见与东财首封中位偏差 '+frame.metrics.medianSeenMinusFbt.toFixed(1)+' 秒（'+frame.metrics.delaySamples+' 只）' : '')+
    (frame.poolCooldown ? ' · 东财退避中' : '')) : '盘中实录 · '+events.length+' 次状态变化';
  if (!radarView.play) renderLimitEvents(live ? events : events.slice(-60).reverse());
  const groups=$('limit-sectors');
  const openNames=new Set([...groups.querySelectorAll('details[open]')].map(d=>d.dataset.name));
  const sectors=(frame?.sectors || []).map(g=>'<details data-name="'+esc(g.name)+'"'+(openNames.has(g.name)?' open':'')+
    '><summary>'+esc(g.name)+' · '+g.members.length+' 只 · '+esc(radarClock(g.first))+'</summary>'+
    g.members.map(m=>'<div>'+radarStock(m)+' '+esc(m.role)+' '+esc(radarClock(m.time))+'</div>').join('')+'</details>').join('');
  if (groups.innerHTML!==sectors) groups.innerHTML=sectors || '暂无已确认首封';
  const seats=new Set(frame?.seats || []);
  const rows=live ? [...(frame?.broken || []),...(frame?.stocks || [])] : frame?.broken || [];
  const items=rows.map(r=>'<div class="radar-item">'+radarStock(r)+' '+esc(r.state)+
    (live && frame.seatsOpen ? ' <button class="reset action-ghost" data-limit-seat="'+esc(r.symbol)+'" data-action="'+
       (seats.has(r.symbol)?'remove':'add')+'">'+(seats.has(r.symbol)?'移出席位':'加入临时席位')+'</button>' : '')+'</div>').join('');
  if ($('limit-broken').innerHTML!==items) $('limit-broken').innerHTML=items || '暂无记录';
  $('limit-play').hidden=!events.length || live && !frame.closePools?.sealed;
  if (!live) radarView.tape=events;
}

function limitPollDelay(frame, now=Date.now()) {
  if (frame?.status==='盘后补录' || (frame?.closePools?.sealed===true &&
      now>=Date.parse(frame.date+'T15:05:00+08:00'))) return 30000;
  return 3000;
}

async function pollLimitRadar(generation) {
  try {
    const next=await workbenchRequest('/limit-live');
    if (generation!==radarView.generation) return;
    const changed=next.updated!==liveLimits?.updated || next.ready!==liveLimits?.ready ||
      next.groupQuoteArchive!==liveLimits?.groupQuoteArchive;
    liveLimits=next;
    if (changed) { overview(next); renderFilters(); }
    renderLimitPanel(next,true);
  } catch(error) {
    if (generation===radarView.generation) $('limit-status').textContent='雷达读取失败 · '+error.message;
  } finally {
    if (generation===radarView.generation) radarView.timer=setTimeout(()=>pollLimitRadar(generation),limitPollDelay(liveLimits));
  }
}

function stopLimitPlayback() {
  clearInterval(radarView.play); radarView.play=null;
  $('limit-play').textContent='播放当日实录';
}

function syncLimitRadar(page) {
  clearTimeout(radarView.timer);
  const generation=++radarView.generation;
  stopLimitPlayback();
  $('limit-switch').hidden=!served;
  const live=page==='review' && Boolean(state.limitLive);
  if (live) $('kpis').setAttribute('data-columns','5');
  else $('kpis').removeAttribute('data-columns');
  $('kpis').setAttribute('aria-label',live ? '实时涨停概览' : '收盘概览');
  $('trade-day').disabled=live;
  $('archive-date-control').hidden=live;
  if (page!=='review') return;
  const panels=$('review-panels'), leading=$(live ? 'limit-panel' : 'review-rankings');
  if (panels.firstElementChild !== leading) panels.insertBefore(leading,panels.firstElementChild);
  for (const id of ['pulse','quality','capacity']) $(id).hidden=live;
  $('limit-live').setAttribute('aria-pressed',String(live));
  $('limit-archive').setAttribute('aria-pressed',String(!live));
  $('title').textContent=live ? '盘中涨停雷达' : '收盘复盘';
  overview(selected()); renderFilters();
  if (!live) renderResearch(selected());
  renderLimitPanel(live ? liveLimits : selected()?.limitRadar,live);
  if (live) pollLimitRadar(generation);
}

for (const [id,live] of [['limit-live',true],['limit-archive',false]]) $(id).addEventListener('click',event=>{
  event.stopPropagation();
  state.limitLive=live; state.group=''; state.level=0;
  syncLimitRadar('review');
});
$('trade-day').addEventListener('change',()=>{if (reviewing()) syncLimitRadar('review');});
$('limit-play').addEventListener('click',async event=>{
  event.stopPropagation();
  if (radarView.play) { stopLimitPlayback(); return; }
  if (state.limitLive) {
    const generation=radarView.generation;
    try {
      const tape=await workbenchRequest('/limit-live?timeline=1&day='+encodeURIComponent(liveLimits.date));
      if (generation!==radarView.generation) return;
      radarView.tape=tape.events;
    } catch(error) { $('limit-action-status').textContent=error.message; return; }
  }
  if (!radarView.tape.length) return;
  let i=0;
  $('limit-play').textContent='暂停回放';
  const step=()=>{
    i++;
    renderLimitEvents(radarView.tape.slice(Math.max(0,i-60),i).reverse());
    if (i>=radarView.tape.length) stopLimitPlayback();
  };
  radarView.play=setInterval(step,450); step();
});
$('limit-panel').addEventListener('click',async event=>{
  const button=event.target.closest('button');
  if (!button) return;
  event.stopPropagation();
  const frame=selected(), symbol=button.dataset.radarStock;
  if (symbol) {
    if (!detail(symbol,undefined,frame)) openStockDetail({symbol,code:symbol.slice(2),name:button.textContent},
      {},frame?.date || state.day);
    return;
  }
  if (!button.dataset.limitSeat) return;
  button.disabled=true;
  try {
    const result=await workbenchRequest('/limit-seat',{day:frame.date,symbol:button.dataset.limitSeat,action:button.dataset.action});
    $('limit-action-status').textContent=result.message;
    syncLimitRadar('review');
  } catch(error) { $('limit-action-status').textContent=error.message; }
  finally { button.disabled=false; }
});
