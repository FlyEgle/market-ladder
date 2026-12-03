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

function paintRefresh(status) {
  const labels={running:'正在刷新',busy:'后台正在归档',waiting:'归档状态已更新',deferred:'等待收盘数据',done:'刷新完成',provisional:'收盘初版',warning:'归档已更新',error:'刷新未完成',skipped:'本次未更新'};
  const panel=$('refresh-status'), button=$('workbench-refresh');
  if (!labels[status.state]) return;
  panel.hidden=false;
  panel.dataset.state=status.state;
  button.disabled=['running','busy'].includes(status.state);
  const retry=status.nextRetry && Date.parse(status.nextRetry);
  const text={
    'workbench-refresh':button.disabled ? '刷新中…' : '刷新',
    'refresh-label':labels[status.state],
    'refresh-message':[status.day, status.message || status.error].filter(Boolean).join(' · '),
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
    paintRefresh(status);
    refreshView.state=status.state;
    if (status.archivedAt && status.archivedAt !== data[0]?.captured) refreshView.pending=true;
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

async function workbenchRequest(route, data) {
  const signal=AbortSignal.timeout(9000);
  const response = await fetch(route, data === undefined ? {cache:'no-store',signal} :
    {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data),signal});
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

if (served) {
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

function openWorkbenchPage(page) {
  wb.page = page;
  if (!served) return;
  clearTimeout(wb.timer);
  if (page === 'settings') {
    workbenchRequest('/settings').then(showWorkbenchSettings).catch(error => {
      $('settings-status').textContent = error.message;
    });
  }
  if (page === 'sprite') pollTape();
  if (page === 'catalyst') loadCatalyst();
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

async function pollTape() {
  if (wb.page !== 'sprite' || wb.busy) return;
  wb.busy = true;
  const started = performance.now();
  try {
    wb.sprite = await workbenchRequest('/state');
    if (wb.page === 'sprite') {
      playTapeEvents(wb.sprite);
      paintTapeLists();
      await refreshTapeChart();
    }
  } catch (error) { $('sprite-health').textContent = '行情状态暂不可用'; }
  finally {
    wb.busy = false;
    if (wb.page === 'sprite') wb.timer = setTimeout(pollTape, Math.max(0,3000-(performance.now()-started)));
  }
}

function guessSelection(rows) {
  if (rows.some(row => row.symbol === wb.symbol)) return;
  wb.symbol = rows[0]?.symbol || '';
  wb.chart = null;
  wb.cursor = null;
}

function paintTapeLists() {
  const data = wb.sprite;
  const rows = data.rows || [], sectors = data.sectors || [], events = data.events || [];
  const options = new Map(rows.map(row => [row.symbol,row]));
  guessSelection(rows);
  $('sprite-date').textContent = [data.day && '盯盘日 ' + data.day, data.poolSource && '选股日 ' + data.poolSource].filter(Boolean).join(' · ');
  $('sprite-health').textContent = [data.phase, rows.length ? '有效报价 ' + (data.fresh ?? 0) + '/' + rows.length : '',
    data.priority || '', rows.length ? '可用基准 ' + rows.filter(row=>row.ready).length + '/' + rows.length : '',
    data.latency == null ? '' : data.latency + ' ms'].filter(Boolean).join(' · ');
  const index = data.index || {};
  const staleIndex = index.time && Date.now()/1000 - index.time > 12;
  $('sprite-index').textContent = index.price ? '深成指 ' + price(index.price) + ' ' + tapePercent(index.change) +
    (staleIndex ? ' · 行情已停更' : ' · 60秒 ' + tapePercent(index.speed) + ' · 3分钟 ' + tapePercent(index.speed3m) +
      (index.resonant ? ' · 放量上冲' : '')) : '等待深成指行情';
  const delivery=data.delivery||{};
  const waiting=(delivery.pending||0)+(delivery.sending||0);
  const trouble=['unconfirmed','rejected','retry_exhausted','destination_changed','expired','rate_limited','oversize']
    .reduce((count,state)=>count+(delivery[state]||0),0);
  $('sprite-delivery').textContent=[waiting ? '飞书待发 '+waiting : '',trouble ? '未确认或未送达 '+trouble : ''].filter(Boolean).join(' · ');
  renderAuction(data.auction);
  $('sprite-issues').hidden = !data.issues?.length;
  patchTapeMarkup($('sprite-issues').querySelector('ul'),(data.issues || []).map(issue => '<li>' + esc(issue) + '</li>').join(''));
  const score = row => $('sprite-sort').value === 'multiple' ? row.multiple : row.quote?.change;
  const compare = (a,b) => Number(Boolean(b.pinned))-Number(Boolean(a.pinned)) ||
    (score(b) ?? -Infinity) - (score(a) ?? -Infinity) || a.code.localeCompare(b.code);
  const renderRow = row => {
    const q = row.quote, stale = q && (Date.now()/1000 - q.time > 9);
    const label = q ? (q.price >= q.vwap ? 'VWAP 上方' : 'VWAP 下方') + (stale ? ' · 旧报价' : '') : '等待行情';
    return '<button class="tape-stock" data-live-key="' + esc(row.symbol) + '" data-tape-stock="' + esc(row.symbol) + '" aria-pressed="' + (row.symbol === wb.symbol) + '">' +
      '<b>' + esc(row.name) + '</b><strong class="' + (q?.change >= 0 ? 'up' : 'down') + '">' + tapePercent(q?.change) + '</strong>' +
      '<small>' + esc(row.code + ' · ' + label + (row.swapSurvivor ? ' · ' + row.advance : '')) + '</small><small>' + tapeMultiple(row.multiple) + '</small>' +
      '<span class="tape-progress" data-tone="'+(q?.change>0?'up':q?.change<0?'down':'neutral')+'" aria-hidden="true"><i style="width:' +
      Math.min(100, Math.max(0,(row.multiple ?? 0) * 40)) + '%"></i></span>' +
      '<small class="tape-amount">' + (row.rolling == null ? '60 秒积累中' : '60 秒 ' + money(row.rolling)) +
      ' · 30秒 ' + tapePercent(row.speed) + (row.ready ? '' : ' · 基准待补') + '</small></button>';
  };
  const stockContainer = $('sprite-stocks');
  const universe = new Set(sectors.flatMap(group => group.codes));
  const renderGroup = (key, name, members) => members.length ? '<section class="tape-group" data-live-key="'+esc(key)+'"><h3>' + esc(name) + '</h3>' +
    members.sort(compare).map(renderRow).join('') + '</section>' : '';
  patchTapeMarkup(stockContainer, rows.length ? sectors.map(group => renderGroup(group.key,group.kind === 'industry' ? cleanIndustry(group.name) : group.name,
    group.codes.map(code=>options.get(code)).filter(Boolean))).join('') +
    renderGroup('unassigned','其他入池股', rows.filter(row=>!universe.has(row.symbol))) : '<div class="empty">等待当天观察池。</div>');
  patchTapeMarkup($('sprite-events'),events.length ? [...events].sort((a,b)=>b.time-a.time).map(event => {
    const resonance = event.kind === '板块集体异动';
    return '<button class="tape-event' + (resonance ? ' resonance' : '') + '" data-live-key="'+esc(tapeEventKey(event))+
      '" data-tape-stock="' + esc(event.symbol) + '">' +
      '<strong>' + esc(event.stage || event.kind) + '</strong><time>' + tapeClock.format(event.time*1000) + '</time>' +
      '<span>' + (resonance ? esc(event.sectorName) + ' · ' + event.members.length + ' 只三分钟内同步异动' :
        esc(event.name) + ' · ' + tapePercent(event.gain) + ' · ' + tapeMultiple(event.multiple) + ' · ' + money(event.amount)) +
      (event.indexResonance ? ' · 🔥深成指共振' : '') + '</span></button>';
  }).join('') : '<div class="empty">暂无异动' + (rows.length && rows.every(row=>!row.ready) ? ' · 半路点火基准待补' : '') + '</div>');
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

async function refreshTapeChart() {
  const row = wb.sprite?.rows?.find(item=>item.symbol===wb.symbol);
  if (!row) { paintTapeChart(); return; }
  const code = row.symbol, day = wb.sprite.day;
  const version = ++wb.chartVersion;
  try {
    const result = await workbenchRequest('/series?' + new URLSearchParams({symbol:code,day}));
    if (wb.symbol === code && version === wb.chartVersion) wb.chart = result;
  } catch {}
  if (wb.symbol === code) paintTapeChart();
}
