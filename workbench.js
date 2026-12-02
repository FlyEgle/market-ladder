const wb = {page:'review', theme:'light', sprite:null, chart:null, symbol:'', cursor:null, busy:false, timer:null, chartVersion:0};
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
$('theme-switch').addEventListener('click', () => applyTheme(wb.theme === 'dark' ? 'light' : 'dark'));

async function workbenchRequest(route, data) {
  const response = await fetch(route, data === undefined ? {cache:'no-store'} :
    {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw Error(result.error || '本地服务暂不可用');
  return result;
}

function showWorkbenchSettings(config) {
  $('feishu-enabled').checked = config.enabled;
  $('exclude-loss').checked = config.excludeLoss;
  $('exclude-star').checked = config.excludeStar;
  $('feishu-status').textContent = (config.configured ? '机器人已配置' : '尚未配置机器人') +
    ' · ' + (config.enabled ? '实发已开启' : '实发已关闭');
  $('test-card').disabled = !config.configured;
}

if (served) {
  for (const id of ['watch-settings','feishu-form']) $(id).hidden = false;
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
  $('watch-settings').addEventListener('submit', async event => {
    event.preventDefault();
    try {
      showWorkbenchSettings(await workbenchRequest('/settings', {
        excludeLoss:$('exclude-loss').checked, excludeStar:$('exclude-star').checked}));
      $('watch-settings-status').textContent = '已保存，下次生成观察池时生效';
    } catch (error) { $('watch-settings-status').textContent = error.message; }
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
  if (page === 'watch' || page === 'settings') {
    workbenchRequest('/settings').then(showWorkbenchSettings).catch(error => {
      $(page === 'watch' ? 'watch-settings-status' : 'settings-status').textContent = error.message;
    });
  }
  if (page === 'sprite') pollTape();
}

const tapeClock = new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
const tapeMinutes = new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hour12:false});
const toSlot = stamp => {
  const [hour,minute] = tapeMinutes.format(stamp*1000).split(':').map(Number);
  return hour*60+minute;
};
const slotLabel = slot => String(Math.floor(slot/60)).padStart(2,'0') + ':' + String(Math.floor(slot%60)).padStart(2,'0');
const tapePercent = amount => amount == null ? '—' : pct(amount);
const tapeMultiple = amount => amount == null ? '—' : amount.toFixed(2) + '×';
const tapeCanvas = $('sprite-canvas');

async function pollTape() {
  if (wb.page !== 'sprite' || wb.busy) return;
  wb.busy = true;
  try {
    wb.sprite = await workbenchRequest('/state');
    if (wb.page === 'sprite') {
      paintTapeLists();
      await refreshTapeChart();
    }
  } catch (error) { $('sprite-health').textContent = '行情状态暂不可用'; }
  finally {
    wb.busy = false;
    if (wb.page === 'sprite') wb.timer = setTimeout(pollTape, 3000);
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
  $('sprite-issues').hidden = !data.issues?.length;
  $('sprite-issues').querySelector('ul').innerHTML = (data.issues || []).map(issue => '<li>' + esc(issue) + '</li>').join('');
  const score = row => $('sprite-sort').value === 'multiple' ? row.multiple : row.quote?.change;
  const compare = (a,b) => (score(b) ?? -Infinity) - (score(a) ?? -Infinity) || a.code.localeCompare(b.code);
  const renderRow = row => {
    const q = row.quote, stale = q && (Date.now()/1000 - q.time > 9);
    const label = q ? (q.price >= q.vwap ? 'VWAP 上方' : 'VWAP 下方') + (stale ? ' · 旧报价' : '') : '等待行情';
    return '<button class="tape-stock" data-tape-stock="' + esc(row.symbol) + '" aria-pressed="' + (row.symbol === wb.symbol) + '">' +
      '<b>' + esc(row.name) + '</b><strong class="' + (q?.change >= 0 ? 'up' : 'down') + '">' + tapePercent(q?.change) + '</strong>' +
      '<small>' + esc(row.code + ' · ' + label) + '</small><small>' + tapeMultiple(row.multiple) + '</small>' +
      '<span class="tape-progress" aria-hidden="true"><i style="width:' + Math.min(100, Math.max(0,(row.multiple ?? 0) * 40)) + '%"></i></span>' +
      '<small class="tape-amount">' + (row.rolling == null ? '60 秒积累中' : '60 秒 ' + money(row.rolling)) +
      (row.ready ? '' : ' · 基准待补') + '</small></button>';
  };
  const stockContainer = $('sprite-stocks');
  const stockFocus = stockContainer.contains(document.activeElement) ? document.activeElement.dataset.tapeStock : null;
  const universe = new Set(sectors.flatMap(group => group.codes));
  const renderGroup = (name, members) => members.length ? '<section class="tape-group"><h3>' + esc(name) + '</h3>' +
    members.sort(compare).map(renderRow).join('') + '</section>' : '';
  stockContainer.innerHTML = rows.length ? sectors.map(group => renderGroup(group.kind === 'industry' ? cleanIndustry(group.name) : group.name,
    group.codes.map(code=>options.get(code)).filter(Boolean))).join('') +
    renderGroup('其他入池股', rows.filter(row=>!universe.has(row.symbol))) : '<div class="empty">等待当天观察池。</div>';
  if (stockFocus) [...stockContainer.querySelectorAll('button')].find(row=>row.dataset.tapeStock===stockFocus)?.focus({preventScroll:true});
  const pulses = resonanceItems(events, sectors);
  $('sprite-events').innerHTML = events.length ? [...events, ...pulses].sort((a,b)=>b.time-a.time).map(event =>
    '<button class="tape-event' + (event.resonance ? ' resonance' : '') + '" data-tape-stock="' + esc(event.symbol) + '">' +
    '<strong>' + esc(event.kind) + '</strong><time>' + tapeClock.format(event.time * 1000) + '</time>' +
    '<span>' + (event.resonance ? esc(event.name) : esc(event.name) + ' · ' + tapePercent(event.gain) + ' · ' +
    tapeMultiple(event.multiple) + ' · ' + money(event.amount)) + '</span></button>').join('') :
    '<div class="empty">' + (rows.length && rows.every(row=>!row.ready) ?
      '同分钟有效样本未满 12 天，暂未启用放量信号。' : '暂无符合条件的异动。') + '</div>';
}

function resonanceItems(events, sectors) {
  const result = [];
  const byTime = [...events].sort((a,b)=>a.time-b.time);
  for (let from=0; from<byTime.length;) {
    let to=from+1;
    while (to<byTime.length && byTime[to].time-byTime[from].time < 3) to++;
    const batch = byTime.slice(from,to);
    const groups = sectors.map(group=>({group, hits:batch.filter(item=>group.codes.includes(item.symbol))}))
      .map(item=>({...item,count:new Set(item.hits.map(hit=>hit.symbol)).size}))
      .filter(item=>item.count>=2).sort((a,b)=>b.count-a.count);
    const used = new Set();
    for (const item of groups) {
      const hits = item.hits.filter(hit=>!used.has(hit.symbol));
      const symbols = new Set(hits.map(hit=>hit.symbol));
      if (symbols.size<2) continue;
      const leader = hits.at(-1);
      result.push({resonance:true, symbol:leader.symbol, time:leader.time, kind:'板块共振',
        name:cleanIndustry(item.group.name) + ' · ' + symbols.size + ' 只同步异动'});
      for (const symbol of symbols) used.add(symbol);
    }
    from=to;
  }
  return result;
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

const tapeXMinute = slot => slot < 780 ? slot-570 : slot-780+120;

function paintTapeChart() {
  if (!tapeCanvas || wb.page !== 'sprite') return;
  const row = wb.sprite?.rows?.find(item=>item.symbol===wb.symbol);
  const q = row?.quote;
  $('sprite-chart-title').textContent = row ? row.name + ' ' + row.code : '个股分时';
  $('sprite-chart-meta').textContent = row ? '昨收 ' + price(row.reference) + ' · ' + row.history + '/20 日完整历史' +
    (row.ready ? '' : ' · 基准待补') : '';
  $('sprite-last').textContent = q ? price(q.price) + '  ' + tapePercent(q.change) : '';
  $('sprite-last').className = q?.change >= 0 ? 'up' : 'down';
  const {width,height} = tapeCanvas.getBoundingClientRect();
  if (width<150 || height<100) return;
  const scale = window.devicePixelRatio || 1;
  const backingWidth = Math.round(width*scale), backingHeight = Math.round(height*scale);
  if (tapeCanvas.width !== backingWidth || tapeCanvas.height !== backingHeight) {
    tapeCanvas.width=backingWidth; tapeCanvas.height=backingHeight;
  }
  const ctx=tapeCanvas.getContext('2d');
  ctx.setTransform(scale,0,0,scale,0,0); ctx.clearRect(0,0,width,height);
  const data = wb.chart;
  if (!row || !data || (!data.minute.length && !data.ticks.length)) {
    $('sprite-chart-note').textContent = row ? '等待有效分时数据。' : '从观察池选择一只股票。';
    return;
  }
  const ink = getComputedStyle(document.documentElement);
  const quiet = ink.getPropertyValue('--quiet').trim();
  const line = ink.getPropertyValue('--line').trim();
  const medianLine = ink.getPropertyValue('--tape-median').trim();
  const priceLine = ink.getPropertyValue('--tape-price').trim();
  const vwapLine = ink.getPropertyValue('--tape-vwap').trim();
  const upColor = ink.getPropertyValue('--red').trim();
  const downColor = ink.getPropertyValue('--green').trim();
  const center = row.reference || q?.price || data.minute[0]?.[1] || data.ticks[0]?.[1];
  const rawTicks = new Map(data.minute.map(([slot,last,vwap])=>[Math.floor(slot),[slot,last,vwap]]));
  for (const tick of data.ticks) rawTicks.set(Math.floor(tick[0]),tick);
  const ticks = [...rawTicks.values()].filter(tick=>Number.isFinite(tick[1])).sort((a,b)=>a[0]-b[0]);
  const extremes = ticks.flatMap(row=>row.slice(1)).filter(Number.isFinite);
  const span = Math.max(center*.005,...extremes.map(price=>Math.abs(price-center)))*1.08;
  const left=52, right=width-53, high=16, bottom=height*.66, volumeTop=bottom+22, volumeBottom=height-24;
  const x = slot => left + Math.max(0,Math.min(240,tapeXMinute(slot))) / 240 * (right-left);
  const y = price => bottom - (price-(center-span))/(2*span)*(bottom-high);
  const amounts = data.minute.map(([slot,, ,amount])=>[slot,amount]).filter(([,amount])=>Number.isFinite(amount));
  const maxAmount = Math.max(1,...amounts.map(item=>item[1]),...data.median.map(item=>item[1]));
  const v = value => volumeBottom - value / maxAmount * (volumeBottom-volumeTop);
  const plot = (values, coord, color, thickness=1.35) => {
    ctx.strokeStyle=color; ctx.lineWidth=thickness; ctx.beginPath();
    let pass=false, prev=null;
    for (const point of values) {
      const coords=coord(point);
      if (!coords) { pass=false; prev=null; continue; }
      if (pass && tapeXMinute(point[0])-tapeXMinute(prev)<5) ctx.lineTo(...coords); else ctx.moveTo(...coords);
      pass=true; prev=point[0];
    }
    ctx.stroke();
  };
  ctx.font='11px system-ui,sans-serif'; ctx.fillStyle=quiet; ctx.textBaseline='middle'; ctx.lineWidth=1;
  for (let i=0;i<5;i++) {
    const value=center+span*(1-i/2), py=y(value);
    ctx.strokeStyle=i===2?quiet:line; ctx.setLineDash(i===2?[4,4]:[]);
    ctx.beginPath(); ctx.moveTo(left,py); ctx.lineTo(right,py); ctx.stroke(); ctx.setLineDash([]);
    ctx.textAlign='right'; ctx.fillText(value.toFixed(2),left-6,py);
    ctx.textAlign='left'; ctx.fillText(i===2?'0%':tapePercent((value/center-1)*100),right+6,py);
  }
  ctx.fillStyle=quiet; ctx.textAlign='right'; ctx.fillText('成交额',left-6,volumeTop+5);
  ctx.textAlign='center';
  for (const [slot,label] of [[570,'09:30'],[630,'10:30'],[690,'11:30 / 13:00'],[840,'14:00'],[900,'15:00']]) {
    ctx.fillText(label,x(slot),height-10);
  }
  const barWidth=Math.max(1, (right-left)/290);
  for (let index=0;index<data.minute.length;index++) {
    const [slot,last,,amount]=data.minute[index];
    if (!Number.isFinite(amount)) continue;
    ctx.fillStyle=last >= (data.minute[index-1]?.[1] ?? center) ? upColor : downColor;
    ctx.globalAlpha=.45; ctx.fillRect(x(slot)-barWidth/2,v(amount),barWidth,volumeBottom-v(amount)); ctx.globalAlpha=1;
  }
  plot(data.median,([slot,amount])=>[x(slot),v(amount)],medianLine);
  plot(ticks,([slot,,value])=>Number.isFinite(value)?[x(slot),y(value)]:null,vwapLine);
  plot(ticks,([slot,price])=>[x(slot),y(price)],priceLine,1.8);
  ctx.fillStyle=upColor;
  for (const event of data.events) {
    const slot=toSlot(event.time);
    ctx.beginPath(); ctx.arc(x(slot),y(event.price),4,0,Math.PI*2); ctx.fill();
  }
  let focus=ticks.at(-1);
  if (wb.cursor != null && ticks.length) {
    focus=ticks.reduce((closest,tick)=> Math.abs(x(tick[0])-wb.cursor)<Math.abs(x(closest[0])-wb.cursor)?tick:closest);
    ctx.strokeStyle=quiet; ctx.setLineDash([3,3]); ctx.beginPath();
    ctx.moveTo(x(focus[0]),high); ctx.lineTo(x(focus[0]),volumeBottom); ctx.stroke(); ctx.setLineDash([]);
  }
  const median = focus && new Map(data.median).get(Math.floor(focus[0]));
  $('sprite-chart-note').textContent = focus ? slotLabel(focus[0]) + ' · 价格 ' + price(focus[1]) +
    ' · VWAP ' + price(focus[2]) + ' · 同分钟基准 ' + (median == null ? '待补' : money(median)) : '等待有效分时数据。';
}

if (tapeCanvas) {
  $('sprite-sort').addEventListener('change', () => { if (wb.sprite) paintTapeLists(); });
  for (const id of ['sprite-stocks','sprite-events']) $(id).addEventListener('click', event => {
    const stock = event.target.closest('[data-tape-stock]');
    if (!stock) return;
    wb.symbol=stock.dataset.tapeStock; wb.chart=null; wb.cursor=null;
    paintTapeLists(); paintTapeChart(); refreshTapeChart();
  });
  tapeCanvas.addEventListener('pointermove', event => {
    wb.cursor=event.clientX-tapeCanvas.getBoundingClientRect().left;
    paintTapeChart();
  });
  tapeCanvas.addEventListener('pointerleave', () => { wb.cursor=null; paintTapeChart(); });
  tapecanvasObserve();
}

function tapecanvasObserve() {
  new ResizeObserver(paintTapeChart).observe(tapeCanvas);
}
