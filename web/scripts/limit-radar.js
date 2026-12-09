const radarView = {timer:null, play:null, generation:0, tape:[], key:''};
const radarClock = stamp => new Date(stamp*1000).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
const radarPercent = n => typeof n==='number' ? (n*100).toFixed(1)+'%' : '—';

function limitWarnings(metrics={}) {
  return {blow:metrics.blowRate>.4 ? '分歧拐点' : '', premium:metrics.premium<0 ? '情绪退潮' : ''};
}

function renderLimitMetrics(frame) {
  const m=frame?.metrics || {}, highest=m.highest || [];
  const warnings=limitWarnings(m);
  $('kpis').innerHTML=kpi('涨停 / 跌停',value(m.sealed)+' / '+value(m.down),
      '撬板稳住 '+value(m.floorUnsealed)+' · 回封埋人 '+value(m.floorFailed),
      {warning:m.floorFailed>m.floorUnsealed ? '回封偏多' : ''})+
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

function radarListSize(id, count) {
  const more=$(id+'-more');
  more.hidden=count<=6;
  if (more.hidden) {
    more.setAttribute('aria-expanded','false');
    $(id).setAttribute('data-expanded','false');
  }
  more.textContent=more.getAttribute('aria-expanded')==='true'?'收起':'展开全部 ('+count+')';
  more.setAttribute('data-count',String(count));
}
for (const id of ['limit-events','limit-sectors','limit-broken']) {
  const more=$(id+'-more');
  more.addEventListener('click',()=>{
    const expanded=more.getAttribute('aria-expanded')!=='true';
    more.setAttribute('aria-expanded',String(expanded));
    $(id).setAttribute('data-expanded',String(expanded));
    radarListSize(id,Number(more.getAttribute('data-count')));
  });
}

function renderLimitEvents(items) {
  radarListSize('limit-events',items.length);
  $('limit-events').innerHTML=items.map(e=>'<li class="radar-entry"><time>'+esc(radarClock(e.stamp))+'</time>'+radarStock(e)+
    '<span class="radar-state" data-kind="'+esc(e.kind)+'">'+esc(e.kind)+'</span><small>'+esc(e.source)+'</small></li>').join('') || '<li>暂无状态变化</li>';
}

function renderFloorPanel(frame, live) {
  const panel=$('limit-floor-events'), seats=new Set(frame?.seats || []);
  const rows=(frame?.floors || []).map(row=>{
    const inSeat=seats.has(row.symbol);
    const state=row.state==='回封跌停' ? '回封埋人' : row.state;
    const labels=[...(row.labels || []), ...(row.riskBlocked ? ['基本面排雷'] : [])];
    const themes=(row.concepts || []).slice(0,2).join('、');
    const vwap=row.aboveVwap==null ? '均价待核' : row.aboveVwap ? '站上VWAP' : '均价下方';
    const action=live && frame.seatsOpen ? '<button class="reset action-ghost" data-limit-seat="'+esc(row.symbol)+
      '" data-action="'+(inSeat?'remove':'add')+'"'+(row.riskBlocked&&!inSeat?' disabled':'')+'>'+
      (inSeat?'移出席位':row.riskBlocked?'已排雷':'加入临时席位')+'</button>' : '—';
    return '<tr'+(row.riskBlocked?' class="floor-blocked"':'')+'><td>'+radarStock(row)+'<small>'+
      esc(labels.join(' · ') || '普通标的')+'</small></td><td>'+esc(themes || '—')+'</td><td>'+
      esc(money(row.amount60))+'<small>撬板窗口 '+esc(money(row.unseal_amount))+'</small></td><td>'+
      esc(pct(row.rebound))+'</td><td><span class="radar-state" data-kind="'+esc(row.state)+'">'+esc(state)+
      '</span><small>'+esc(vwap)+'</small></td><td>'+action+'</td></tr>';
  }).join('');
  const html=rows ? '<table><thead><tr><th>股票 / 辨识度</th><th>核心概念</th><th>近60秒成交额</th>'+
    '<th>距跌停反弹</th><th>状态</th><th>临时席位</th></tr></thead><tbody>'+rows+'</tbody></table>' :
    (frame?.metrics?.floorUnsealed==null ? '<p class="panel-note">当前快照尚无撬板盘口实录，等待交易时段采样。</p>' :
      '<p class="panel-note">暂无符合条件的跌停撬板实录</p>');
  if (panel.innerHTML!==html) panel.innerHTML=html;
  const watch=frame?.floorWatch || [];
  const count=frame?.metrics?.floorWatchCount;
  $('limit-floor-watch-title').textContent='重点跌停盯防（高辨识度封死 '+value(count)+' 只）'+
    (count>watch.length ? ' · 展示 '+watch.length+' 只' : '');
  const body=watch.map(r=>'<tr'+(r.riskBlocked?' class="floor-blocked"':'')+'><td>'+radarStock(r)+
    '<small>'+esc([...(r.labels || []), ...(r.riskBlocked?['基本面排雷']:[])].join(' · '))+
    '</small></td><td>'+esc((r.concepts || []).slice(0,2).join('、') || '—')+
    '</td><td>封单 '+esc(money(r.sell_seal_now))+' / 峰 '+esc(money(r.sell_seal_peak))+
    '</td><td>'+esc(money(r.amount60))+'</td><td>'+esc(radarClock(r.updated))+'</td></tr>').join('');
  const detail=body ? '<table><thead><tr><th>股票 / 辨识度</th><th>核心概念</th><th>卖一封单 / 日内峰值</th>'+
    '<th>近60秒成交额（估）</th><th>盘口采样</th></tr></thead><tbody>'+body+'</tbody></table>' :
    '<p class="panel-note">'+(count==null?'暂无盯防快照':'暂无符合条件的封死盘口')+'</p>';
  const list=$('limit-floor-watch-rows');
  if (list.innerHTML!==detail) list.innerHTML=detail;
}

function renderLimitPanel(frame,live) {
  $('limit-panel').hidden=!live && !frame;
  if (!frame && !live) return;
  renderFloorPanel(frame,live);
  $('limit-rotation-panel').hidden=!live;
  if (live) {
    const target=$('limit-rotation'), inSeats=new Set(frame?.seats || []);
    const closed=frame?.closePools?.sealed || ['收盘核验','盘后补录'].includes(frame?.status);
    const emptyText=closed ? '已收盘，本帧没有盘中走强篮子记录。下一交易日 09:35 起按最新归档篮子计算。' :
      '09:35 起按昨日篮子核算，等待覆盖充足的走强板块。';
    const open=new Set([...target.querySelectorAll('details[open]')].map(el=>el.dataset.basket));
    const markup=(frame?.liveSectors || []).map(g=>'<details data-basket="'+esc(g.key)+'"'+(open.has(g.key)?' open':'')+
      '><summary>'+esc(g.key?.startsWith('industry:')?cleanIndustry(g.name):g.name)+' · 相对超额 '+esc(pct(g.excess))+(Number.isFinite(g.liveRelVolRatio)?' · 相对放量 '+g.liveRelVolRatio.toFixed(2)+'×':'')+
      ' · 折算量比 '+g.liveVolRatio.toFixed(2)+'× · 昨日'+esc(g.previousState==='UNKNOWN'?'覆盖不足':g.previousState)+'</summary>'+
      g.members.map(m=>'<div class="radar-item">'+radarStock(m)+' '+esc(pct(m.change))+
        (frame.seatsOpen?' <button class="reset action-ghost" data-limit-seat="'+esc(m.symbol)+'" data-basket="'+esc(g.key)+
          '" data-action="'+(inSeats.has(m.symbol)?'remove':'add')+'">'+(inSeats.has(m.symbol)?'移出席位':'加入临时席位')+'</button>':'')+'</div>').join('')+'</details>').join('') ||
      '<p class="panel-note">'+emptyText+'</p>';
    if (target.innerHTML!==markup) target.innerHTML=markup;
  }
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
  radarListSize('limit-sectors',frame?.sectors?.length || 0);
  const seats=new Set(frame?.seats || []);
  const rows=live ? [...(frame?.broken || []),...(frame?.stocks || [])] : frame?.broken || [];
  radarListSize('limit-broken',rows.length);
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

function applyRadarFrame(next, generation, pushed=false) {
  if (generation!==radarView.generation || document.hidden) return;
  const changed=pushed || next.updated!==liveLimits?.updated || next.ready!==liveLimits?.ready ||
    next.groupQuoteArchive!==liveLimits?.groupQuoteArchive;
  liveLimits=next;
  if (changed) { overview(next); renderFilters(); }
  renderLimitPanel(next,true);
}

async function pollLimitRadar(generation) {
  if (generation!==radarView.generation || document.hidden) return;
  const schedule=()=>{ if (generation===radarView.generation && !document.hidden)
    radarView.timer=setTimeout(()=>pollLimitRadar(generation),limitPollDelay(liveLimits)); };
  if (typeof startStream==='function' && limitPollDelay(liveLimits)===3000 &&
      startStream('limit',next=>{
        if (generation!==radarView.generation) return;
        applyRadarFrame(next,generation,true);
        if (limitPollDelay(next)>3000) { closeStream('limit'); schedule(); }
      },()=>pollLimitRadar(generation))) return;
  try {
    applyRadarFrame(await workbenchRequest('/limit-live'),generation);
  } catch(error) {
    if (generation===radarView.generation) $('limit-status').textContent='雷达读取失败 · '+error.message;
  } finally { schedule(); }
}

function stopLimitPlayback() {
  clearInterval(radarView.play); radarView.play=null;
  $('limit-play').textContent='播放当日实录';
}

function syncLimitRadar(page) {
  if (typeof closeStream==='function') closeStream('limit');
  clearTimeout(radarView.timer);
  const generation=++radarView.generation;
  stopLimitPlayback();
  $('limit-switch').hidden=!served;
  const live=page==='review' && Boolean(state.limitLive);
  if (live) $('kpis').setAttribute('data-columns','5');
  else $('kpis').removeAttribute('data-columns');
  $('kpis').setAttribute('aria-label',live ? '实时涨停概览' : '收盘概览');
  $('trade-day').disabled=live || (typeof archiveLoading !== 'undefined' && archiveLoading);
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
function openRadarStock(symbol, name, feed, period='intraday') {
  const frame=liveLimits;
  const stock=(frame.stocks || []).find(r=>r.symbol===symbol) ||
    (frame.broken || []).find(r=>r.symbol===symbol) ||
    [...(frame.floors || []), ...(frame.floorWatch || [])].find(r=>r.symbol===symbol) ||
    (frame.liveSectors || []).flatMap(group=>group.members || []).find(r=>r.symbol===symbol) || {};
  openStockDetail({...stock, symbol, code:symbol.slice(2), name:stock.name || name || symbol,
    groups:stock.groups?.length ? stock.groups : (stock.concepts || []).map(x=>'concept:'+x)},
    {},frame.date,feed,period,'radar');
}

$('limit-panel').addEventListener('click',async event=>{
  const button=event.target.closest('button');
  if (!button) return;
  event.stopPropagation();
  const frame=selected(), symbol=button.dataset.radarStock;
  if (symbol) {
    if (state.limitLive && liveLimits?.date) openRadarStock(symbol,button.textContent);
    else if (!detail(symbol,undefined,frame)) openStockDetail({symbol,code:symbol.slice(2),name:button.textContent},
      {},frame?.date || state.day);
    return;
  }
  if (!button.dataset.limitSeat) return;
  button.disabled=true;
  try {
    const result=await workbenchRequest('/limit-seat',{day:liveLimits?.date || frame.date,symbol:button.dataset.limitSeat,
      action:button.dataset.action,...(button.dataset.basket?{cluster:button.dataset.basket}:{})});
    $('limit-action-status').textContent=result.message;
    syncLimitRadar('review');
  } catch(error) { $('limit-action-status').textContent=error.message; }
  finally { button.disabled=false; }
});
