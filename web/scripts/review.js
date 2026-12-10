const researchChart = {api:null, series:null, period:'day', session:null};
function chartPalette() {
  const style=getComputedStyle(document.documentElement);
  const get=key=>style.getPropertyValue(key).trim();
  return {fontFamily:style.fontFamily,card:get('--card'),quiet:get('--quiet'),line:get('--line'),grid:get('--grid'),red:get('--red'),price:get('--tape-price'),
    vwap:get('--tape-vwap'),median:get('--tape-median'),index:get('--tape-index'),
    volumeUp:get('--chart-volume-up'),volumeDown:get('--chart-volume-down')};
}

function lhbLabel(entry) {
  if (!entry?.listed) return '—';
  return entry.tags?.length ? entry.tags.join(' / ') : entry.seatChecked ? '上榜 · 席位已核' : '上榜 · 席位待核';
}

function lhbBadges(entry) {
  return entry?.signals?.length ? entry.signals.map(signal => '<span class="badge seat-signal" data-style="'+
    esc(signal.style)+'">'+esc(signal.label)+'</span>').join(' ') : esc(lhbLabel(entry));
}

const seatCatalogue = JSON.parse($('seat-data').textContent);
let activeSeat;
let seatRequest = 0;
const seatType = kind => seatCatalogue.kinds[kind] || '类型待核';

function seatAliasBadges(seat, prefix='') {
  const aliases = new Map((seat.aliases || []).map(alias => [alias.name,alias.style]));
  return [...aliases].map(([name,style]) => '<span class="badge seat-alias seat-signal" data-style="'+
    esc(style || 'neutral')+'">'+prefix+esc(name)+'</span>').join(' ');
}

function seatLabels(seat) {
  return '<span class="badge">' + esc(seatType(seat.kind)) + '</span>' + seatAliasBadges(seat,'市场别名 · ');
}

function catalogueSeatLink(row) {
  const aggregate = row.kind === 'institution' || row.kind === 'connect';
  if (!row.key || (aggregate && !row.count))
    return '<span>'+esc(row.name)+'</span> <small class="panel-note">汇总席位 · 暂无逐笔披露</small>';
  return '<button class="tname" type="button" data-seat-key="'+esc(row.key)+'" aria-pressed="'+
    (row.key===activeSeat)+'" aria-haspopup="dialog">'+esc(row.name)+'</button>'+
    (aggregate ? ' <small class="panel-note">查看匿名汇总披露</small>' : '');
}

function setSeatView(view) {
  const catalogue = view === 'catalogue';

  const catalogueWasHidden = $('seat-catalogue').hidden;
  $('seat-board').hidden = catalogue;
  $('seat-catalogue').hidden = !catalogue;
  $('seat-board-note').hidden = catalogue;
  $('seat-views').querySelectorAll('button').forEach(btn => btn.setAttribute('aria-pressed', btn.dataset.seatView === view));
  if (catalogue && catalogueWasHidden) renderSeatCatalogue();
}

function renderSeatCatalogue() {
  const term = $('seat-search').value.trim().toLowerCase();
  const kind = $('seat-kind-filter').value;
  const rows = seatCatalogue.rows.filter(row =>
    (!kind || (kind === 'alias' ? row.aliases.length : row.kind === kind)) &&
    (!term || [row.name, ...row.aliases.map(alias=>alias.name)].some(name=>name.toLowerCase().includes(term))));
  $('seat-count').textContent = rows.length > 100 ? '显示前 100 个 / '+rows.length+' 个' : rows.length+' 个席位';
  $('seat-catalogue-rows').innerHTML = rows.length ? rows.slice(0,100).map(row =>
    '<tr data-selected="'+(row.key===activeSeat)+'"><td>'+catalogueSeatLink(row)+'</td><td>'+
    esc(seatType(row.kind))+'</td><td>'+(seatAliasBadges(row) || '—')+
    '</td><td class="num">'+value(row.count)+'</td><td>'+esc(row.last || '—')+'</td></tr>').join('')
    : '<tr><td colspan="5" class="empty">无符合条件的席位。</td></tr>';
}

function offlineSeatHistory(key) {
  const records = [];
  for (const session of data) {
    for (const stock of session.seatBoard || []) {
      for (const report of stock.lhb.seatReports || []) {
        for (const seat of report.seats.filter(item => item.seatKey === key)) {
          records.push({...seat, day:session.date, code:stock.code, name:stock.name, reason:report.reason, multiday:report.multiday});
        }
      }
    }
  }
  return records.slice(0,100);
}

async function openSeatHistory(key) {
  const entry = seatCatalogue.rows.find(row => row.key === key);
  if (!entry) return;
  activeSeat = key;
  const request = ++seatRequest;
  const dialog = $('seat-history');
  const section = $('seat-history-content');
  $('seat-history-title').textContent = entry.name;
  $('seat-history-tags').innerHTML = seatLabels(entry);
  $('seat-catalogue-rows').querySelectorAll('button[data-seat-key]').forEach(button => {
    const selected = button.dataset.seatKey === key;
    button.setAttribute('aria-pressed', selected);
    button.closest('tr').setAttribute('data-selected', selected);
    if (selected) button.scrollIntoView({block:'nearest',behavior:'smooth'});
  });
  section.innerHTML = '<div class="empty">正在读取席位披露…</div>';
  if (!dialog.open) dialog.showModal();
  let records;
  try {
    if (served) {
      const response = await fetch('/seat?' + new URLSearchParams({key}), {signal:AbortSignal.timeout(8000)});
      if (!response.ok) throw new Error('席位记录暂缺');
      records = (await response.json()).records || [];
    } else {
      records = offlineSeatHistory(key);
    }
  } catch {
    records = offlineSeatHistory(key);
  }
  if (request !== seatRequest || !dialog.open) return;
  const evidence = entry.aliases.map(alias => '<li>' + esc(alias.name) +
    (alias.sourceDate ? ' · '+esc(alias.sourceDate) : '') + ' · <a href="'+esc(alias.url)+
    '" target="_blank" rel="noopener noreferrer">'+esc(alias.source)+'</a></li>').join('');
  const note = ['institution','connect'].includes(entry.kind) ? '此席位按匿名通道汇总。下列记录仅能核对披露日和金额，无法追溯单家机构。' : '金额为榜单披露值。';
  section.innerHTML = (evidence ? '<ul class="seat-evidence">'+evidence+'</ul>' : '')+'<p class="panel-note">'+esc(note)+
    ' 最近 100 条 · 东方财富 / adata</p>'+
    (records.length ? '<div class="overflow"><table aria-label="席位披露记录"><thead><tr><th>交易日</th><th>股票</th><th>上榜原因</th><th>买入</th><th>卖出</th><th>净额</th></tr></thead><tbody>'+
      records.map(row => '<tr><td>'+esc(row.day)+'</td><td>'+esc(row.name)+' '+esc(row.code)+'</td><td class="seat-reason">'+
        esc(row.reason)+(row.multiday ? ' <span class="badge">多日累计</span>' : '')+'</td><td>'+money(row.buy)+'</td><td>'+
        money(row.sell)+'</td><td class="'+(row.net>0?'up':row.net<0?'down':'')+'">'+money(row.net)+'</td></tr>').join('')+
      '</tbody></table></div>' : '<div class="empty">本地归档暂未出现该席位。</div>');
}

$('seat-history').addEventListener('close',()=>{seatRequest++;});
$('seat-kind-filter').insertAdjacentHTML('beforeend', Object.entries(seatCatalogue.kinds).map(([kind,label])=>
  '<option value="'+esc(kind)+'">'+esc(label)+'</option>').join(''));
$('seat-search').addEventListener('input', renderSeatCatalogue);
$('seat-kind-filter').addEventListener('change', renderSeatCatalogue);
document.addEventListener('click', event => {
  const button = event.target.closest('button[data-seat-view],button[data-seat-key]');
  if (!button) return;
  if (button.dataset.seatView) return setSeatView(button.dataset.seatView);
  if (stockDialog.open) stockDialog.close();
  if (location.hash !== '#lhb') location.hash = 'lhb';
  setSeatView('catalogue');
  openSeatHistory(button.dataset.seatKey);
});

function newestSeatReport(stock) {
  return stock.lhb.reports?.[0];
}

function compareNumbers(a, b, direction = -1) {
  if (!Number.isFinite(a)) return Number.isFinite(b) ? 1 : 0;
  if (!Number.isFinite(b)) return -1;
  return direction * (a - b);
}

function renderSeatBoard(session) {
  const all = session?.seatBoard || [];
  const checked = all.filter(row => row.lhb.seatChecked).length;
  const pending = session?.issues?.some(item => item.label === '龙虎榜仍在分批披露，待补齐');
  const note = all.length ? all.length + ' 只上榜 · 席位已核 ' + checked + '/' + all.length + ' · 东方财富 / adata'
    : '当前交易日暂无龙虎榜归档';
  $('seat-board-note').textContent = note + (pending ? ' · 龙虎榜仍在分批披露，待补齐' : '');

  const term = $('lhb-search').value.trim().toLowerCase();
  const market = $('lhb-market').value, verified = $('lhb-verified').value, flow = $('lhb-flow').value;
  const sort = $('lhb-sort').value || 'net';
  const rows = all.filter(row => (!market || row.market === market)
    && (!verified || Boolean(row.lhb.seatChecked) === (verified === 'yes'))
    && (!flow || (flow === 'buy' ? row.net > 0 : row.net < 0))
    && (!term || [row.name, row.code, ...(row.lhb.reports || []).map(report=>report.reason)]
      .some(value=>String(value ?? '').toLowerCase().includes(term))));
  const metric = row => sort === 'amount' ? newestSeatReport(row)?.amount : sort === 'change' ? row.change : row.net;
  rows.sort((a,b) => (sort === 'code' ? 0 : compareNumbers(metric(a),metric(b),sort === 'sell' ? 1 : -1))
    || a.code.localeCompare(b.code));
  $('lhb-count').textContent = all.length ? '显示 ' + rows.length + ' / ' + all.length + ' 只' : '';
  $('seat-board-rows').innerHTML = rows.length ? rows.map(row => {
    const report = newestSeatReport(row);
    return '<tr><td><button class="tname" data-stock="'+esc(row.symbol)+'" data-stock-feed="lhb">'+esc(row.name)+' <span>'+esc(row.code)+'</span></button></td>'
      + '<td class="'+(row.change > 0 ? 'up' : row.change < 0 ? 'down' : '')+'">'+esc(pct(row.change))+'</td>'
      + '<td class="seat-reason">'+esc(report?.reason || '待补')+'</td><td class="num">'+esc(money(report?.amount))+'</td>'
      + '<td class="num '+(row.net > 0 ? 'up' : row.net < 0 ? 'down' : '')+'">'+esc(money(row.net))+'</td><td>'+lhbBadges(row.lhb)+'</td></tr>';
  }).join('') : '<tr><td colspan="6" class="empty">'+(all.length ? '没有符合筛选条件的上榜股。' : '暂无已归档龙虎榜。')+'</td></tr>';
}

const lhbFilters = ['lhb-search','lhb-market','lhb-verified','lhb-flow','lhb-sort'];
for (const id of lhbFilters) $(id).addEventListener(id === 'lhb-search' ? 'input' : 'change', ()=>renderSeatBoard(selected()));
$('lhb-clear').addEventListener('click', () => {
  for (const id of lhbFilters) $(id).value = id === 'lhb-sort' ? 'net' : '';
  renderSeatBoard(selected());
});

// A historical weekly input can affect every later archived temperature.
const pendingAttention = new Map();

function syncAttention(session) {
  const day=session?.date, entry=pendingAttention.get(day);
  if (!entry) return;
  if (!entry.request) {
    entry.request=workbenchRequest('/attention?'+new URLSearchParams({day})).then(view=>{
      if (entry!==pendingAttention.get(day)) return;
      pendingAttention.delete(day);
      session.marketAttention=view;
      if (selected()===session) renderAttention(session);
    }).catch(error=>{
      entry.request=null;
      if (selected()===session && entry===pendingAttention.get(day))
        $('attention-message').textContent='指数已保存，温度计更新失败：'+error.message;
    });
  }
  return entry.request;
}

const attentionTones={'情绪过热':'hot','冰点试错':'warm','地量磨底':'cool','退潮初段':'cool','常规震荡':'neutral'};
const attentionFields=[['attention-wechat','wechat_index'],['attention-douyin','douyin_index']];
const attentionNumber=v=>Number.isFinite(v)?v.toLocaleString('zh-CN'):'·';
let attentionSaving=false;

function attentionSaveState(){
  $('attention-save').disabled=attentionSaving || ![...attentionFields.map(([id])=>$(id).value),$('attention-note').value.trim()].some(v=>v!=='');
}

function fillAttention(day,row={}){
  $('attention-day').value=day;
  for(const [id,key] of attentionFields){
    $(id).value=row[key] ?? '';
    $(id.replace('attention-','attention-clear-')).hidden=row[key]==null;
  }
  $('attention-note').value=row.note || '';
  attentionSaveState();
}

function renderAttention(session) {
  const a=session?.marketAttention || {}, pctile=v=>Number.isFinite(v)?(v*100).toFixed(1)+'%':'·';
  const status=a.status || '沉淀中', badge=(label,tone)=>'<span class="signal-badge" data-tone="'+tone+'">'+esc(label)+'</span>';
  $('attention-state').textContent=status;
  $('attention-state').setAttribute('data-tone',attentionTones[status] || 'neutral');
  $('attention-progress').textContent='热度 '+(a.hotDays || 0)+'/20 日 · 微信 '+(a.wechatWeeks || 0)+'/8 周'+(a.wechatConfirmation?' · 微信低位印证':'');
  const fields=[
    ['两市成交额 · 250日分位',pctile(a.amount_pct250),'60日分位 '+pctile(a.amount_pct60),a.amountSignal?badge(a.amountSignal,'neutral'):''],
    ['成交额 / 近250日峰值',pctile(a.amount_peak_ratio),'换手中位数 '+(Number.isFinite(a.median_turnover)?a.median_turnover.toFixed(2)+'%':'·')],
    ['场内 Top20 绝对热度',attentionNumber(a.hot_top20_sum),a.heatNote || (a.hotDays || 0)+' 个交易日 · '+(a.hot_source || '暂无采样')],
    ['最近微信指数',attentionNumber(a.latestWechat),(a.wechatDay || '尚无记录')+' · '+(a.wechatWeeks || 0)+' / 8 周']
  ];
  $('attention-metrics').innerHTML=fields.map(([k,v,hint,signal])=>'<div><small>'+esc(k)+'</small><strong>'+esc(v)+'</strong><small>'+esc(hint)+' '+(signal||'')+'</small></div>').join('');
  $('attention-entry').hidden=!served;
  const history=a.recentWechat || [];
  $('attention-recent').innerHTML=history.map(r=>'<li><time>'+esc(r.day)+'</time><strong>微信 '+attentionNumber(r.wechat_index)+'</strong>'+
    (r.douyin_index!=null?'<span>抖音 '+attentionNumber(r.douyin_index)+'</span>':'')+
    (r.note?'<span>'+esc(r.note)+'</span>':'')+(served?'<button type="button" class="reset action-ghost" data-week="'+esc(r.day)+'">修正</button>':'')+'</li>').join('') || '<li>暂无周度微信记录</li>';
  if ($('attention-day').getAttribute('data-archive')!==session?.date) {
    $('attention-day').setAttribute('data-archive',session?.date || '');
    fillAttention(session?.date || '',a);
    $('attention-message').textContent='';
  }
  return syncAttention(session);
}

function editAttentionDay(day){
  const recent=selected()?.marketAttention?.recentWechat || [];
  const record=recent.find(r=>r.day===day) || data.find(s=>s.date===day)?.marketAttention;
  fillAttention(day, record);
}

$('attention-day').addEventListener('change',()=>editAttentionDay($('attention-day').value));
$('attention-recent').addEventListener('click',e=>{
  const day=e.target.closest('[data-week]')?.dataset.week;
  if (day && served) { $('attention-entry').open=true; editAttentionDay(day); $('attention-wechat').focus(); }
});
$('attention-form').addEventListener('input',attentionSaveState);

async function saveAttention(body) {
  if (attentionSaving) return;
  attentionSaving=true; attentionSaveState();
  try {
    const a=await workbenchRequest('/attention-manual',body);
    const archive=data.find(s=>s.date===a.day);
    if (archive) archive.marketAttention=a;
    pendingAttention.delete(a.day);
    for (const row of data) if (row.date>a.day) pendingAttention.set(row.date,{});
    if ($('attention-day').value===a.day) fillAttention(a.day,a);
    $('attention-message').textContent='已记录 '+a.day;
    await renderAttention(selected());
  } catch(error) { $('attention-message').textContent=error.message; }
  finally {attentionSaving=false;attentionSaveState();}
}

for (const [id,key] of attentionFields) $(id.replace('attention-','attention-clear-')).addEventListener('click',()=>
  saveAttention({day:$('attention-day').value,[key]:null}));
$('attention-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const body={day:$('attention-day').value};
  for (const [id,key] of attentionFields) if ($(id).value!=='') body[key]=Number($(id).value);
  if ($('attention-note').value.trim()) body.note=$('attention-note').value.trim();
  if (Object.keys(body).length>1) await saveAttention(body);
});

function renderResearch(session) {
  renderAttention(session);
  renderSeatBoard(session);
  const p=session?.pulse;
  const currentIndex=p?.index||{};
  $('pulse-cycle').textContent=p?.cycle||'待归档';
  $('pulse-cycle').dataset.tone = cycleTone(p?.cycle);
  $('pulse-position').textContent=p ? p.position+(p.basis?' · '+p.basis:'') : '等待市场快照';
  $('pulse-index-text').textContent=currentIndex.close ? price(currentIndex.close)+'  '+pct(currentIndex.change) : '暂无同日指数行情';
  $('pulse-index-text').className=currentIndex.change>0 ? 'up' : currentIndex.change<0 ? 'down' : '';
  const metrics=[
    [p?.full?'沪深 A 股成交额':'沪深已覆盖成交额', money(p?.amount),p?.expected ? '覆盖 '+value(p.coverage)+' / '+value(p.expected) : ''],
    ['较前日量能',pct(p?.change),p?.change==null?'可比样本待补':'同范围收盘快照',p?.change],
    ['涨停 / 跌停',p ? [p.limitUp,p.limitDown] : '—',p && !p.full ? '跌停为报价样本' : ''],
    ['涨家 / 跌家',p ? [p.up,p.down] : '—','同日快照'],
    ['炸板率',p?.blowRate!=null?(p.blowRate*100).toFixed(1)+'%':'—',p?.touched ? p.opened+' 炸板 / '+p.touched+' 触板' : ''],
    ['昨涨停溢价',pct(p?.premium),p?.previousCount ? '有效 '+p.premiumCount+' / '+p.previousCount : '前日档待补',p?.premium],
    ['连板晋级率',p?.promotion!=null?(p.promotion*100).toFixed(1)+'%':'—',
      p?.promotionPending ? p.promotionPending+' 只待核' : p?.promotion!=null ? p.promoted+' 只晋级' : ''],
    ['深成指涨跌',pct(currentIndex.change),currentIndex.close ? '收 ' + price(currentIndex.close) : '指数待补',currentIndex.change],
  ];
  $('pulse-metrics').innerHTML=metrics.map(([label,amount,hint,direction]) =>
    '<div><small>'+esc(label)+'</small><strong class="'+(direction>0?'up':direction<0?'down':'')+'">'+(Array.isArray(amount)
      ? '<b class="up">'+esc(value(amount[0]))+'</b><i class="pair-divider"> / </i><b class="down">'+esc(value(amount[1]))+'</b>'
      : esc(amount))+
    '</strong><span>'+esc(hint)+'</span></div>').join('');
  const ordered=new Map((session?.groups||[]).map((row,i)=>[row.name,i]));
  const caps=session?.capacity||[];
  $('capacity-note').textContent=caps.length ? (p?.full ? '按收盘成交额降序' : '按有效报价样本成交额降序') : '当前归档无容量榜';
  const opens = new Set([...(session?.stocks||[]),...(session?.observation?.stocks||[]),...(session?.seatBoard||[])].map(row=>row.symbol));
  $('capacity-rows').innerHTML=caps.length ? caps.map((row,i)=>{
    const themes=[...row.themes].sort((a,b)=>(ordered.get(a)??1e6)-(ordered.get(b)??1e6)).slice(0,3).join('、')||'—';
    const title=esc(row.name)+' <span>'+esc(row.code)+'</span>';
    const name=opens.has(row.symbol)?'<button class="tname" data-stock="'+esc(row.symbol)+'">'+title+'</button>':title;
    return '<tr><td class="num">'+(i+1)+'</td><td>'+name+'</td><td class="num">'+money(row.amount)+'</td><td class="'+
      (row.change>=0?'up':'down')+'">'+pct(row.change)+'</td><td>'+metricNumber(row.turnover,'%')+'</td><td>'+money(row.floatCap)+'</td><td>'+esc(themes)+
      '</td><td>'+lhbBadges(row.lhb)+'</td></tr>';
  }).join('') : '<tr><td colspan="8" class="empty">暂无已归档容量人气榜。</td></tr>';
  researchChart.session=session;
  drawReviewIndex();
}

function cycleTone(cycle = '') {
  if (/主升|高潮/.test(cycle)) return 'hot';
  if (/混沌|分歧|轮动|抱团/.test(cycle)) return 'mixed';
  if (/退潮|冰点|防守/.test(cycle)) return 'cold';
  return 'neutral';
}

function drawReviewIndex() {
  const container=$('pulse-chart');
  const lib=window.LightweightCharts;
  if (!lib || container.clientWidth<80) return;
  const {period,session}=researchChart;
  const palette=chartPalette();
  const layout={background:{type:lib.ColorType.Solid,color:palette.card},textColor:palette.quiet,fontFamily:palette.fontFamily};
  if (!researchChart.api) {
    researchChart.api=lib.createChart(container,{width:container.clientWidth,height:container.clientHeight,layout,
      grid:{vertLines:{visible:false},horzLines:{color:palette.grid}},rightPriceScale:{entireTextOnly:true,scaleMargins:{top:.19,bottom:.13},minimumWidth:68},
      timeScale:{timeVisible:false,secondsVisible:false,fixLeftEdge:true,fixRightEdge:true,tickMarkFormatter:time=>typeof time==='number' ?
        new Date(time*1000).toLocaleTimeString('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit'}) : null}});
    researchChart.series=researchChart.api.addLineSeries({color:palette.price,lineWidth:2,priceLineVisible:false});
  }
  const {api,series}=researchChart;
  api.resize(container.clientWidth,container.clientHeight);
  api.applyOptions({layout,timeScale:{timeVisible:period==='minute'},grid:{horzLines:{color:palette.grid}}});
  series.applyOptions({color:palette.price});
  const index=session?.pulse?.index;
  const rows=period==='day' ? (index?.day||[]).map(([time,,,,value])=>({time,value})) :
    (index?.minute||[]).map(([clock,value])=>({time:Date.parse(session.date+'T'+clock.slice(0,2)+':'+clock.slice(2)+':00+08:00')/1000,value}));
  series.setData(rows);
  if (rows.length) api.timeScale().fitContent();
}

$('pulse').addEventListener('click', event=>{
  const button=event.target.closest('[data-index]');
  if (!button) return;
  researchChart.period=button.dataset.index;
  $('pulse').querySelectorAll('[data-index]').forEach(item=>item.setAttribute('aria-pressed',item===button));
  drawReviewIndex();
});
new ResizeObserver(drawReviewIndex).observe($('pulse-chart'));
