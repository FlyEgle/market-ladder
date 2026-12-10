const wb = {page:'review', theme:'light', sprite:null, chart:null, symbol:'', cursor:null, busy:false, timer:null, chartVersion:0};
const refreshView={state:'idle',requested:false,pending:false,timer:null,version:0};
try { wb.theme = localStorage.getItem('market-ladder-theme') === 'dark' ? 'dark' : 'light'; } catch {}

function applyTheme(theme) {
  wb.theme = theme;
  document.documentElement.dataset.theme = theme;
  $('theme-switch').textContent = theme === 'dark' ? '浅色' : '深色';
  try { localStorage.setItem('market-ladder-theme', theme); } catch {}
  if (wb.page === 'sprite') paintTapeChart();
  if ($('detail').open) paintMarketChart();
}
applyTheme(wb.theme);
$('theme-switch').addEventListener('click', () => { applyTheme(wb.theme === 'dark' ? 'light' : 'dark'); if (wb.page === 'review') renderResearch(selected()); });
const refreshClock=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hour12:false});

function paintRefreshButton(state) {
  const button=$('workbench-refresh');
  button.hidden=!['review','lhb','watch'].includes(wb.page);
  const panel=$('refresh-status');
  panel.hidden=button.hidden || !panel.dataset.state;
  button.disabled=['running','busy'].includes(state);
  button.textContent=button.disabled ? '归档更新中…' : served ? '刷新收盘归档' : '重载归档页面';
  button.title='';
}

function spriteLive(state) {
  if (['收盘回看','离线回看','已结束监控'].includes(state?.phase)) return false;
  return state?.mode ? state.mode === 'live' :
    Boolean(state?.updated && state.phase !== '已结束监控');
}

function paintWorkbenchMode(state) {
  const badge=$('workbench-mode');
  badge.hidden=wb.page !== 'sprite';
  if (badge.hidden) return;
  const live=spriteLive(state);
  const reviewing=state?.mode==='live' && !live;
  const label=reviewing ? '服务在线 · 收盘回看' : live ? (state.phase === '监控中' ? '实盘监控中' : '实盘模式') :
    served && !state ? '正在确认服务模式…' : '离线预览模式';
  if (badge.textContent!==label) badge.textContent=label;
  badge.setAttribute('data-mode',state?.mode==='live' || live?'live':'preview');
  badge.title=state?.phase || '';
}

function paintRefresh(status) {
  const labels={running:'正在刷新',busy:'后台正在归档',waiting:'归档状态已更新',deferred:'等待收盘数据',done:'刷新完成',provisional:'收盘初版',warning:'归档已更新',error:'刷新未完成',skipped:'本次未更新'};
  const panel=$('refresh-status');
  if (status.state==='idle') {
    delete panel.dataset.state;
    paintRefreshButton('idle');
    return;
  }
  if (!labels[status.state]) return;
  panel.dataset.state=status.state;
  paintRefreshButton(status.state);
  const retry=status.nextRetry && Date.parse(status.nextRetry);
  const text={
    'refresh-label':(status.historical || (status.requestDate && status.day < status.requestDate) ? '历史补档 · ' : '') + labels[status.state],
    'refresh-message':[status.day, status.message || status.error,
      ['error','warning','deferred'].includes(status.state) && status.logPath ? '日志 '+status.logPath : null
    ].filter(Boolean).join(' · '),
    'refresh-retry':retry ? (retry>Date.now() ? '预计 '+refreshClock.format(retry)+(status.nextStep==='lhb'?' 龙虎榜补抓':status.nextStep==='verify'?' 自动复核':' 自动重试') : '即将自动重试') : ''
  };
  for (const [id, value] of Object.entries(text)) {
    const element=$(id);
    if (element.textContent!==value) element.textContent=value;
  }
}

function refreshError(error) {
  return error instanceof TypeError || error.name==='TimeoutError' ? '暂时无法连接本机工作台，稍后会重查状态' : error.message;
}

function queueRefreshCheck(delay) {
  clearTimeout(refreshView.timer);
  refreshView.timer=setTimeout(checkRefreshStatus,delay);
}

function refreshStatus(status) {
  if (status.error === '已有归档任务运行' || status.message === '已有归档任务运行') {
    return {...status, state:'busy', message:'后台正在归档，完成后自动更新页面', nextRetry:null};
  }
  return status;
}

async function checkRefreshStatus() {
  const version=++refreshView.version;
  try {
    const status=refreshStatus(await workbenchRequest('/refresh-status'));
    if (version!==refreshView.version) return;
    if (status.ifindAccess) paintIfindAccess(status.ifindAccess);
    paintRefresh(status);
    refreshView.state=status.state;
    if (status.historical ? refreshView.requested && status.state === 'done' : status.archivedAt && status.archivedAt !== data[0]?.captured) refreshView.pending=true;
    const canReload=['review','watch','lhb'].includes(wb.page) && !$('detail').open;
    if (canReload && refreshView.pending) {
      location.reload();
      return;
    }
    const waiting=['running','busy'].includes(status.state);
    if (!waiting) refreshView.requested=false;
    queueRefreshCheck(waiting ? 1500 : 15000);
  } catch (error) {
    if (version!==refreshView.version) return;
    if (!refreshView.requested) paintRefresh({state:'error',error:refreshError(error)});
    queueRefreshCheck(refreshView.requested ? 1500 : 12000);
  }
}

$('workbench-refresh').addEventListener('click', async () => {
  if (!['review','lhb','watch'].includes(wb.page)) return;
  if (!served) { location.reload(); return; }
  clearTimeout(refreshView.timer);
  const version=++refreshView.version;
  refreshView.requested=true;
  refreshView.state='running';
  paintRefresh({state:'running',message:'正在向本机工作台提交刷新请求'});
  try {
    const status=refreshStatus(await workbenchRequest('/refresh', {}));
    if (version!==refreshView.version) return;
    refreshView.state=status.state;
    paintRefresh(status);
    queueRefreshCheck(status.state==='busy' ? 1500 : 0);
  } catch (error) {
    if (version!==refreshView.version) return;
    const status=refreshStatus({state:'error',error:refreshError(error)});
    refreshView.state=status.state;
    refreshView.requested=status.state==='busy';
    paintRefresh(status);
    queueRefreshCheck(refreshView.requested ? 1500 : 12000);
  }
});

async function workbenchRequest(route, data, timeout=9000, method) {
  const signal=AbortSignal.timeout(timeout);
  const options=data===undefined ? {cache:'no-store',signal} :
    {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data),signal};
  if(method)options.method=method;
  const response=await fetch(route,options);
  const result = await response.json();
  if (!response.ok) throw Error(result.error || '本地服务暂不可用');
  return result;
}

function showWorkbenchSettings(config) {
  $('feishu-enabled').checked = config.enabled;
  $('feishu-status').textContent = (config.configured ? '机器人已配置' : '尚未配置机器人') +
    ' · ' + (config.enabled ? '实发已开启' : '实发已关闭');
  $('test-card').disabled = !config.configured;
}

let holdingModule;
function loadHoldings() {
  if (!$('holding-panel')) return;
  if (!holdingModule) holdingModule=import('/assets/holdings.js').then(m=>m.mountHoldings($,esc,workbenchRequest,()=>wb.sprite, stock=>{
    const day=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());
    openStockDetail(stock,{},day,'notices','intraday','sprite');
  },()=>loadLedger('trade-outcomes')))
    .catch(error=>{holdingModule=null;throw error;});
  holdingModule.then(refresh=>refresh()).catch(error=>{$('holding-status').textContent=error.message;});
}

let ledgerModule;
async function loadLedger(resource) {
  if (!served || !$(resource+'-ledger')?.open) return;
  try {
    ledgerModule ||= import('/assets/ledgers.js').catch(error=>{ledgerModule=null;throw error;});
    const module=await ledgerModule;
    if ($(resource+'-ledger').open) await module.showLedger(resource,$,esc,workbenchRequest);
  } catch(error) { $(resource+'-content').textContent=error.message; }
}

async function loadExtensions(page) {
  const node = $(page === 'watch' ? 'strategy-result' : 'ops-health');
  try {
    const module = await import('/assets/extensions.js');
    const research = page === 'settings' ? {
      report: data[0]?.directionDiscovery, render: directionList, draft: pendingDirectionDraft
    } : null;
    await module.mount(page, $, esc, workbenchRequest, cleanIndustry, research);
    if (research?.draft && pendingDirectionDraft === research.draft) pendingDirectionDraft = null;
  } catch (error) { node.textContent = error.message; }
}

if (served) {
  for (const resource of ['trade-outcomes','judgments']) {
    $(resource+'-ledger')?.addEventListener('toggle',()=>loadLedger(resource));
  }
  $('strategy-replay')?.addEventListener('toggle', () => {
    if ($('strategy-replay').open) loadExtensions('watch');
  });
  queueRefreshCheck(0);
  $('feishu-form').hidden = false;
  for (const id of ['sprite-offline','settings-offline']) $(id).hidden = true;
  $('feishu-form').addEventListener('submit', async event => {
    event.preventDefault();
    const updates = {enabled:$('feishu-enabled').checked};
    for (const key of ['webhook','secret']) {
      const value = $('feishu-' + key).value.trim();
      if (value) updates[key] = value;
    }
    try {
      showWorkbenchSettings(await workbenchRequest('/settings', updates));
      $('feishu-webhook').value = '';
      $('feishu-secret').value = '';
      $('settings-status').textContent = '已保存';
    } catch (error) { $('settings-status').textContent = error.message; }
  });
  $('test-card').addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true;
    $('settings-status').textContent = '正在发送测试卡片';
    try {
      await workbenchRequest('/test-card', {});
      $('settings-status').textContent = '飞书已确认收到测试卡片';
    } catch (error) { $('settings-status').textContent = error.message; }
    finally { button.disabled = false; }
  });
}

// A tab leases one native stream. Stale callbacks cannot close its successor.
const liveStream = {source:null, kind:'', failures:{}, retryAt:{}};

function closeStream(kind) {
  if (!liveStream.source || (kind && kind !== liveStream.kind)) return;
  const source=liveStream.source;
  liveStream.source=null;
  liveStream.kind='';
  source.close();
}

function startStream(kind, receive, fallback) {
  if (!served || document.hidden || typeof EventSource !== 'function' ||
      Date.now() < (liveStream.retryAt[kind] || 0)) return false;
  if (liveStream.source && kind===liveStream.kind) return true;
  closeStream();
  let source;
  function failed() {
    if (liveStream.source !== source) return;
    closeStream(kind);
    const wait=Math.min(60000,3000 * 2 ** (liveStream.failures[kind] || 0));
    liveStream.failures[kind]=Math.min(5,(liveStream.failures[kind] || 0)+1);
    liveStream.retryAt[kind]=Date.now()+wait;
    fallback();
  }
  try { source=new EventSource('/events/'+kind); }
  catch { return false; }
  liveStream.source=source;
  liveStream.kind=kind;
  source.onmessage=event=>{
    if (source !== liveStream.source || document.hidden) return;
    try {
      const next=JSON.parse(event.data);
      liveStream.failures[kind]=0;
      receive(next);
    } catch { failed(); }
  };
  source.onerror=failed;
  return true;
}

function resetTapeStream() {
  closeStream('sprite');
  clearTimeout(wb.timer);
  clearTimeout(wb.chartTimer);
  wb.generation=(wb.generation || 0)+1;
  wb.pendingSprite=null;
}

function syncTapeVisibility() {
  if (!served) return;
  resetTapeStream();
  if (wb.page==='sprite' && !document.hidden) pollTape();
  if (wb.page==='review' && typeof syncLimitRadar==='function' && state.limitLive) {
    if (document.hidden) {
      closeStream('limit');
      clearTimeout(radarView.timer);
      ++radarView.generation;
    } else syncLimitRadar('review');
  }
}

document.addEventListener('visibilitychange',syncTapeVisibility);
window.addEventListener?.('pagehide',()=>{closeStream();});

let reasonControlsModule;
async function refreshReasonArchives() {
  const day=state.day, anchors=[...new Set([data[0]?.date,day].filter(Boolean))];
  const frames=await Promise.all(anchors.map(date=>workbenchRequest('/session?'+new URLSearchParams({day:date}),undefined,30000)));
  for(const [i,frame] of frames.entries()) if (frame.date!==anchors[i] || frame._stub) throw Error('归档日期不一致，请刷新页面。');
  if (state.day!==day) return refreshReasonArchives();
  for(let i=0;i<data.length;i++) data[i]=frames.find(frame=>frame.date===data[i].date) || {date:data[i].date,_stub:true};
  overview(selected());renderFilters();renderWatch(selected());renderResearch(selected());
}
async function initReasonControls(section) {
  const host=$(section==='settings'?'reason-settings':'reason-import');
  if (!served || !host) return;
  try {
    reasonControlsModule ||= import('/assets/reason-controls.js').catch(error=>{reasonControlsModule=null;throw error;});
    const mod=await reasonControlsModule;
    mod.mount(section,{$,esc,formatReviewTime,request:workbenchRequest,frame:selected,days:()=>data.map(s=>s.date),refresh:refreshReasonArchives});
  } catch {$(section==='settings'?'hithink-status':'reason-import-status').textContent='页面控件未加载，请刷新重试。';}
}
function openWorkbenchPage(page) {
  wb.page = page;
  paintRefreshButton(refreshView.state);
  paintWorkbenchMode(wb.sprite);
  if (!served) return;
  resetTapeStream();
  if (page!=='review') closeStream('limit');
  if (page === 'settings') {
    loadExtensions('settings');
    initReasonControls('settings');
    workbenchRequest('/settings').then(showWorkbenchSettings).catch(error => {
      $('settings-status').textContent = error.message;
    });
  }
  if (page === 'sprite') {loadHoldings();pollTape();}
  if (page === 'catalyst') {
    $('personal-research').hidden = false;
    if (!personalView.busy) loadPersonal();
    loadCatalyst();
  }
}

const tapeClock = new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
const tapeMinutes = new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
const toSlot = stamp => {
  const [hour,minute] = tapeMinutes.format(stamp*1000).split(':').map(Number);
  const slot = hour*60+minute;
  return (slot === 690 || slot === 895) && stamp % 60 === 0 ? slot : slot+1;
};
const slotLabel = slot => String(Math.floor(slot/60)).padStart(2,'0') + ':' + String(Math.floor(slot%60)).padStart(2,'0');
const tapePercent = amount => amount == null ? '—' : pct(amount);
const tapeMultiple = amount => amount == null ? '—' : amount.toFixed(2) + '×';
const tapeCanvas = $('sprite-canvas');
const tapeMarkup = new WeakMap();
const tapeSound = {context:null, enabled:false, day:null, seen:new Set()};

function liveKey(node, index) {
  return node.dataset.liveKey || node.tagName + ':' + index;
}

function reconcileTapeChildren(parent, template) {
  const previous = new Map([...parent.children].map((child,index)=>[liveKey(child,index),child]));
  let cursor = parent.firstElementChild;
  [...template.children].forEach((next,index) => {
    const key = liveKey(next,index);
    let node = previous.get(key);
    if (node?.tagName === next.tagName) {
      previous.delete(key);
      for (const attr of [...node.attributes]) if (!next.hasAttribute(attr.name)) node.removeAttribute(attr.name);
      for (const attr of next.attributes) if (node.getAttribute(attr.name) !== attr.value) node.setAttribute(attr.name,attr.value);
      if (!next.childElementCount) {
        if (node.textContent !== next.textContent) node.textContent = next.textContent;
      } else reconcileTapeChildren(node,next);
    } else node = next.cloneNode(true);
    if (node !== cursor) parent.insertBefore(node,cursor);
    cursor = node.nextElementSibling;
  });
  for (const node of previous.values()) node.remove();
}

function patchTapeMarkup(container, html) {
  if (tapeMarkup.get(container) === html) return;
  const template = document.createElement('template');
  template.innerHTML = html;
  const {scrollTop,scrollLeft} = container;
  const focused = container.contains(document.activeElement) && document.activeElement;
  reconcileTapeChildren(container,template.content);
  if (focused?.isConnected && focused !== document.activeElement) focused.focus({preventScroll:true});
  container.scrollTop = scrollTop;
  container.scrollLeft = scrollLeft;
  tapeMarkup.set(container,html);
}

function tapeEventKey(event) {
  return [event.time,event.kind,event.sector||'',event.symbol].join(':');
}

function playTapeEvents(state) {
  const events = state.events || [];
  const seen = new Set(events.map(tapeEventKey));
  const fresh = tapeSound.day === state.day && events.some(event =>
    Date.now()/1000 - event.time >= 0 && Date.now()/1000 - event.time <= 15 && !tapeSound.seen.has(tapeEventKey(event)));
  tapeSound.day = state.day;
  tapeSound.seen = seen;
  const ctx = tapeSound.context;
  if (!fresh || !tapeSound.enabled || ctx?.state !== 'running') return;
  const note = ctx.createOscillator(), envelope = ctx.createGain(), now = ctx.currentTime;
  note.frequency.value = 660;
  envelope.gain.setValueAtTime(0, now);
  envelope.gain.linearRampToValueAtTime(.035, now + .025);
  envelope.gain.exponentialRampToValueAtTime(.001, now + .22);
  note.connect(envelope).connect(ctx.destination);
  note.start(now); note.stop(now + .23);
}

async function applyTapeState(next) {
  wb.pendingSprite=next;
  if (wb.busy) return;
  wb.busy=true;
  try {
    while (wb.pendingSprite && wb.page==='sprite' && !document.hidden) {
      if (wb.sprite?.day !== wb.pendingSprite.day) {
        wb.chart=null; wb.chartError=''; ++wb.chartVersion;
      }
      wb.sprite=wb.pendingSprite;
      wb.pendingSprite=null;
      if (spriteLive(wb.sprite)) playTapeEvents(wb.sprite);
      paintTapeLists();
      loadHoldings();
      await refreshTapeChart();
    }
  } catch { $('sprite-health').textContent='行情状态暂不可用'; }
  finally {
    wb.busy=false;
    if (wb.pendingSprite && wb.page==='sprite' && !document.hidden) applyTapeState(wb.pendingSprite);
  }
}

async function pollTape() {
  if (wb.page!=='sprite' || document.hidden) return;
  clearTimeout(wb.timer);
  const generation=wb.generation, started=performance.now();
  const active=()=>wb.page==='sprite' && !document.hidden && generation===wb.generation;
  const quiet=next=>next && (!spriteLive(next) || ['收盘回看','离线回看','已结束监控'].includes(next.phase));
  if (!quiet(wb.sprite) && startStream('sprite',next=>{
    if (!active()) return;
    applyTapeState(next);
    if (quiet(next)) {
      closeStream('sprite');
      wb.timer=setTimeout(pollTape,30000);
    }
  },()=>{if (active()) pollTape();})) return;
  try {
    const next=await workbenchRequest('/state');
    if (active()) await applyTapeState(next);
  } catch { if (active()) $('sprite-health').textContent='行情状态暂不可用'; }
  finally {
    if (active()) wb.timer=setTimeout(pollTape,Math.max(0,(quiet(wb.sprite)?30000:3000)-(performance.now()-started)));
  }
}

function guessSelection(rows) {
  if (rows.some(row => row.symbol === wb.symbol)) return;
  wb.symbol = rows[0]?.symbol || '';
  wb.chart = null; wb.chartError=''; ++wb.chartVersion;
  wb.cursor = null;
}

const specialTapeRoles = new Set(['盘前催化','DS研判']);

function uniqueTapeRows(rows) {
  const bySymbol=new Map();
  for (const row of rows) {
    const previous=bySymbol.get(row.symbol);
    if (!previous) {
      bySymbol.set(row.symbol,row);
      continue;
    }
    const role = [previous.role,row.role].find(name=>specialTapeRoles.has(name)) || previous.role || row.role;
    const catalystReason = previous.catalystReason || row.catalystReason;
    const quote = (row.quote?.time ?? 0) > (previous.quote?.time ?? 0) ? row.quote : previous.quote || row.quote;
    bySymbol.set(row.symbol,{...previous,role,catalystReason,quote,pinned:previous.pinned||row.pinned});
  }
  return [...bySymbol.values()];
}

function orderTapeRows(rows, events, mode, now) {
  const active = new Map();
  for (const event of events) {
    if (event.time > now || event.time < now-180) continue;
    for (const symbol of [event.symbol,...(event.members || [])])
      active.set(symbol, Math.max(active.get(symbol) || 0,event.time));
  }
  const diff = (a,b) => (b ?? -Infinity) - (a ?? -Infinity);
  return [...rows].sort((a,b) => Number(Boolean(b.pinned))-Number(Boolean(a.pinned)) ||
    Number(specialTapeRoles.has(b.role))-Number(specialTapeRoles.has(a.role)) ||
    (mode==='multiple' ? diff(a.multiple,b.multiple) : (active.get(b.symbol)||0)-(active.get(a.symbol)||0)) ||
    diff(a.quote?.change,b.quote?.change) || a.code.localeCompare(b.code));
}

function paintTapeLists() {
  const data = wb.sprite;
  const live = spriteLive(data), now=Date.now()/1000;
  const sectors = data.sectors || [], events = data.events || [];
  const sorter=$('sprite-sort');
  sorter.options[0].textContent=live ? '按异动 / 涨幅' : '按归档涨幅';
  sorter.options[1].disabled=!live;
  if (!live && sorter.value==='multiple') sorter.value='gain';
  const rows = orderTapeRows(uniqueTapeRows(data.rows || []),live ? events : [],sorter.value,now);
  const options = new Map(rows.map(row => [row.symbol,row]));
  paintWorkbenchMode(data);
  $('sprite-pool-count').textContent=rows.length ? rows.length+' 只' : '';
  guessSelection(rows);
  $('sprite-date').textContent = [data.day && '盯盘日 ' + data.day, data.poolSource && '选股日 ' + data.poolSource].filter(Boolean).join(' · ');
  $('sprite-health').textContent = live ? [data.phase, rows.length ? '有效报价 ' + (data.fresh ?? 0) + '/' + rows.length : '',
    data.priority || '', rows.length ? '可用基准 ' + rows.filter(row=>row.ready).length + '/' + rows.length : '',
    data.latency == null ? '' : data.latency + ' ms'].filter(Boolean).join(' · ') :
    (rows.length ? '已载入 '+rows.length+' 只观察股' : '暂无本日观察池');
  const index = data.index || {};
  const staleIndex = index.time && Date.now()/1000 - index.time > 12;
  $('sprite-index').textContent = index.price ? '深成指 ' + price(index.price) + ' ' + tapePercent(index.change) +
    (!live ? ' · 归档' : staleIndex ? ' · 行情已停更' : ' · 60秒 ' + tapePercent(index.speed) + ' · 3分钟 ' + tapePercent(index.speed3m) +
      (index.resonant ? ' · 放量上冲' : '')) : live ? '等待深成指行情' : '';
  const delivery=data.delivery||{};
  const waiting=(delivery.pending||0)+(delivery.sending||0);
  const trouble=['unconfirmed','rejected','retry_exhausted','destination_changed','expired','rate_limited','oversize']
    .reduce((count,state)=>count+(delivery[state]||0),0);
  $('sprite-delivery').textContent=[waiting ? '飞书待发 '+waiting : '',trouble ? '未确认或未送达 '+trouble : ''].filter(Boolean).join(' · ');
  renderAuction(data.auction);
  $('sprite-issues').hidden = !data.issues?.length;
  patchTapeMarkup($('sprite-issues').querySelector('ul'),(data.issues || []).map(issue => '<li>' + esc(issue) + '</li>').join(''));
  const renderRow = row => {
    const q = row.quote, stale = live && q && (now - q.time > 9);
    const label = live ? (q ? (q.price >= q.vwap ? 'VWAP 上方' : 'VWAP 下方') + (stale ? ' · 旧报价' : '') : '等待行情') : '';
    const meta=[row.code,label,row.swapSurvivor ? row.advance : ''].filter(Boolean).join(' · ');
    const role=row.role ? '<span class="watch-tag">'+esc(row.role)+'</span>' : '';
    const reason=row.catalystReason ? '<small class="tape-reason">'+esc(row.catalystReason)+'</small>' : '';
    return '<button class="tape-stock" data-live-key="' + esc(row.symbol) + '" data-tape-stock="' + esc(row.symbol) + '" aria-pressed="' + (row.symbol === wb.symbol) + '">' +
      '<b>' + esc(row.name) + '</b><strong class="' + (q?.change > 0 ? 'up' : q?.change < 0 ? 'down' : '') + '">' + tapePercent(q?.change) + '</strong>' +
      '<small class="tape-stock-meta">'+ esc(meta) + ' '+role+'</small>' + (live ? '<small>' + tapeMultiple(row.multiple) + '</small>' +
      '<span class="tape-progress" data-tone="'+(q?.change>0?'up':q?.change<0?'down':'neutral')+'" aria-hidden="true"><i style="width:' +
      Math.min(100, Math.max(0,(row.multiple ?? 0) * 40)) + '%"></i></span>' +
      '<small class="tape-amount">' + (row.rolling == null ? '60 秒积累中' : '60 秒 ' + money(row.rolling)) +
      ' · 30秒 ' + tapePercent(row.speed) + (row.ready ? (row.baselineSource==='5分钟折算基准'?' · 5分钟折算基准':'') : ' · 基准待补') + '</small>' : '')+reason+'</button>';
  };
  const grouped=$('sprite-pool-view').value === 'sectors';
  let markup='<div class="empty">等待当天观察池。</div>';
  if (rows.length && !grouped) markup=rows.map(renderRow).join('');
  if (rows.length && grouped) {
    const order=new Map(rows.map(({symbol},i)=>[symbol,i]));
    const universe = new Set(sectors.flatMap(group => group.codes));
    const renderGroup = (key, name, members) => members.length ? '<section class="tape-group" data-live-key="'+esc(key)+'"><h3>' + esc(name) + '</h3>' +
      members.sort((a,b)=>order.get(a.symbol)-order.get(b.symbol)).map(renderRow).join('') + '</section>' : '';
    markup=sectors.map(group => renderGroup(group.key,group.kind === 'industry' ? cleanIndustry(group.name) : group.name,
      [...new Set(group.codes)].map(code=>options.get(code)).filter(Boolean))).join('') +
      renderGroup('unassigned','其他入池股', rows.filter(row=>!universe.has(row.symbol)));
  }
  patchTapeMarkup($('sprite-stocks'),markup);
  patchTapeMarkup($('sprite-events'),events.length ? [...events].sort((a,b)=>b.time-a.time).map(event => {
    const resonance = event.kind === '板块集体异动';
    return '<button class="tape-event' + (resonance ? ' resonance' : '') + '" data-live-key="'+esc(tapeEventKey(event))+
      '" data-tape-stock="' + esc(event.symbol) + '">' +
      '<strong>' + esc(resonance ? event.kind : event.stage || event.kind) + '</strong><time>' + tapeClock.format(event.time*1000) + '</time>' +
      '<span>' + (resonance ? esc(event.sectorName) + ' · ' + event.members.length + ' 只三分钟内同步异动' :
        esc(event.name) + ' · ' + tapePercent(event.gain) + ' · ' + tapeMultiple(event.multiple) + ' · ' + money(event.amount)) +
      (event.indexResonance ? ' · 🔥深成指共振' : '') + '</span></button>';
  }).join('') : '<div class="empty">暂无异动' + (live && rows.length && rows.every(row=>!row.ready) ? ' · 半路点火基准待补' : '') + '</div>');
}

function renderAuction(auction) {
  if (!auction) {
    patchTapeMarkup($('sprite-auction'),'<div class="empty">未归档 09:25 竞价数据。</div>');
    return;
  }
  patchTapeMarkup($('sprite-auction'),'<div class="auction-coverage">有效竞价 ' + auction.rows.length + '/' + auction.expected + '</div>' +
    (auction.rows.length ? auction.rows.map(row=>'<button class="tape-event auction-row" data-tone="'+
      esc(row.tone || (/超预期/.test(row.label)?'positive':/风险/.test(row.label)?'risk':'neutral'))+
      '" data-live-key="'+esc(row.symbol)+'" data-tape-stock="' + esc(row.symbol) +
      '"><strong>' + esc(row.name) + '</strong><b class="' + (row.gap >= 0 ? 'up' : 'down') + '">' + tapePercent(row.gap) +
      '</b><span>' + esc(row.label) + ' · 占昨日 ' + (row.ratio == null ? '—' : (row.ratio*100).toFixed(1) + '%') +
      '</span></button>').join('') : '<div class="empty">暂无有效样本。</div>'));
}

function selectTapeStock(symbol) {
  if (wb.symbol !== symbol) {
    wb.symbol=symbol;
    wb.chart=null;
    wb.chartError='';
    ++wb.chartVersion;
    paintTapeLists();
    paintTapeChart();
  }
  return refreshTapeChart();
}

async function refreshTapeChart() {
  const row = wb.sprite?.rows?.find(item=>item.symbol===wb.symbol);
  if (!row) { paintTapeChart(); return; }
  const code=row.symbol, day=wb.sprite.day, version=wb.chartVersion;
  const key=day+'/'+code+'/'+version;
  if (wb.chartRequest?.key===key) return wb.chartRequest.pending;
  const current=()=>wb.symbol===code && wb.sprite?.day===day && version===wb.chartVersion;
  const pending=(async()=>{
    try {
      const result=await workbenchRequest('/series?'+new URLSearchParams({symbol:code,day}));
      if (!current()) return;
      if (!result.minute?.length && !result.ticks?.length && !result.openMinute)
        throw new Error('暂未取得有效分钟行情');
      if (!((result.reference || row.reference || wb.chart?.reference)>0))
        throw new Error('昨收参考价暂缺');
      if (wb.chart) {
        // A temporary upstream gap can leave just the local minutes in this response.
        const minutes=new Map(wb.chart.minute.map(r=>[r[0],r]));
        for (const r of result.minute) {
          const old=minutes.get(r[0]);
          minutes.set(r[0],[r[0],r[1],r[2] ?? old?.[2],r[3] ?? old?.[3]]);
        }
        result.minute=[...minutes.values()].sort((a,b)=>a[0]-b[0]);
        result.reference ||= wb.chart.reference;
      }
      wb.chart=result;
      wb.chartError='';
    } catch (error) {
      if (!current()) return;
      wb.chartError='分时刷新失败 · '+(error.message || '网络暂不可用')+
        (wb.chart?' · 已保留上次分时':' · 稍后重试');
    }
    if (current()) paintTapeChart();
  })();
  wb.chartRequest={key,pending};
  try { await pending; }
  finally {
    if (wb.chartRequest?.key===key) wb.chartRequest=null;
    if (current() && wb.page==='sprite' && !document.hidden && spriteLive(wb.sprite) &&
        !['收盘回看','离线回看','已结束监控'].includes(wb.sprite.phase)) {
      clearTimeout(wb.chartTimer);
      wb.chartTimer=setTimeout(refreshTapeChart,18000);
    }
  }
}
