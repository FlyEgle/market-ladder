const stockDialog = $('detail');
const canvas = $('stock-chart');
const chartState = {stock:null, data:{}, period:'intraday', feed:'notices', pointer:null, geometry:null, ranges:{}, drag:null, averages:{}, hiddenAverages:new Set(), detailTimer:null, detailVersion:0};
const detailRetryDelays = [5000, 8000, 12000, 15000, 20000, 25000, 35000];
const recentBars = {day:90, week:32, year:10};
const zoomButtons = [...$('chart-zoom').querySelectorAll('[data-zoom]')];
const averagePeriods = ['5','10','20','30','60'];
const averageLegend = $('chart-ma');
averageLegend.innerHTML = averagePeriods.map(period => '<button type="button" data-ma="' + period +
  '" style="--ma-color:var(--ma-' + period + ')" aria-pressed="true"><b>MA' + period +
  '</b><span class="ma-value">—</span></button>').join('');
const averageButtons = [...averageLegend.children];

function metricNumber(value, unit='') {
  return typeof value === 'number' ? value.toFixed(2) + unit : '—';
}

function openStockDetail(stock, data, day, feed = 'notices', initialPeriod = 'intraday', context = '') {
  stopChartDrag();
  Object.assign(chartState, {stock, data, day, detailContext:context, period:initialPeriod, feed, pointer:null, ranges:{}, averages:{}, hiddenAverages:new Set()});
  $('detail-title').textContent = stock.name;
  $('detail-meta').textContent = [stock.code, stock.market, cleanIndustry(stock.industry)].join(' · ');
  $('detail-quote').innerHTML = '<b>' + esc(price(stock.close)) + '</b><span>' + esc(pct(stock.change)) + '</span>';
  const m = data.metrics || {};
  const concepts = stock.groups.filter(key => key.startsWith('concept:')).map(key => key.substring(8));
  const metrics = [
    ['当日换手率', metricNumber(stock.turnover ?? m.turnover, '%')], ['收盘封单额', money(stock.sealAmount)],
    ['收盘成交额', money(stock.amount)], ['流通市值', money(stock.floatCap)],
    ['龙虎榜', lhbLabel(stock.lhb)], ['概念共振', concepts.length ? concepts.length + ' 个概念' : '—'],
  ];
  const renderMetrics = rows => rows.map(([label, val]) =>
    '<div><small>' + esc(label) + '</small><strong>' +
    (label === '龙虎榜' && stock.lhb?.listed ? '<button type="button" class="seat-link" data-feed="lhb">'+esc(val)+'</button>' : esc(val)) +
    '</strong></div>').join('');
  $('detail-metrics').innerHTML = renderMetrics(metrics);
  const facts = stock.streak ? [['板位', rowLevel(stock)], ['首封', stock.firstSeal || '待核验'],
    ['炸板', stock.openTimes ?? '待核验']] : [['板位', '未涨停'], ['20 日成交额中位数', money(stock.medianAmount20)]];
  $('detail-data').innerHTML = facts.map(([label, val]) => '<span>' + esc(label) + '<b>' + esc(val) + '</b></span>').join('');
  $('detail-groups').textContent = concepts.length ? '相关概念 · ' + concepts.join('、') : '';
  stockDialog.showModal();
  stockDialog.scrollTop = 0;
  showMarketChart();
  showFeed();
  $('detail-refresh').hidden = !served || !day;
  $('detail-refresh-status').textContent = '';
  if (served && day) updateStockDetail(stock, day);
}

async function updateStockDetail(stock, day, attempt = 0) {
  if (chartState.stock !== stock || !stockDialog.open) return;
  clearTimeout(chartState.detailTimer);
  const version = ++chartState.detailVersion;
  const status = $('detail-refresh-status');
  let failed = false;
  try {
    const params = new URLSearchParams({symbol:stock.symbol, day});
    if (chartState.detailContext) params.set('context',chartState.detailContext);
    const response = await fetch('/detail?' + params, {signal:AbortSignal.timeout(5000)});
    if (!response.ok) throw new Error('详情暂不可用');
    const data = await response.json();
    if (version !== chartState.detailVersion || !stockDialog.open) return;
    if (Object.keys(data).some(key => JSON.stringify(data[key]) !== JSON.stringify(chartState.data[key]))) {
      const changedKline = ['adjustment','movingAverages'].some(key=>key in data &&
        JSON.stringify(chartState.data[key])!==JSON.stringify(data[key])) ||
        ('day' in data && JSON.stringify(chartState.data.day?.at(-1)) !== JSON.stringify(data.day?.at(-1)));
      chartState.data = {...chartState.data, ...data};
      if (changedKline) chartState.averages = {};
      showMarketChart();
      showFeed();
    }
  } catch {
    failed = true;
  }
  if (version !== chartState.detailVersion || !stockDialog.open) return;
  const needsRetry = failed || chartState.data.adjustment!=='2' || !chartState.data.day?.length || !chartState.data.intraday?.length ||
    (chartState.detailContext==='catalyst' && !Array.isArray(chartState.data.announcements));
  const wait = detailRetryDelays[attempt];
  status.textContent = needsRetry ? (wait ? '详情补档中' : '详情仍有缺项') : '';
  if (needsRetry && wait) chartState.detailTimer = setTimeout(() => updateStockDetail(stock, day, attempt + 1), wait);
}
$('detail-refresh').addEventListener('click', () => updateStockDetail(chartState.stock, chartState.day));

function showFeed() {
  $('feed-types').querySelectorAll('[data-feed]').forEach(button =>
    button.setAttribute('aria-pressed', button.dataset.feed === chartState.feed));
  if (chartState.feed === 'lhb') {
    renderSeatDetails(chartState.stock.lhb);
    return;
  }
  const field = chartState.feed === 'notices' ? 'announcements' : 'news';
  const rows = chartState.data[field];
  if (!rows?.length) {
    $('detail-feed').innerHTML = '<div class="empty">' +
      (rows ? '本次未查到可核验的相关条目。' : '此日期的资讯数据暂缺。') + '</div>';
    return;
  }
  const sorted = [...rows].sort((a,b) => b.date.localeCompare(a.date));
  $('detail-feed').innerHTML = sorted.map(item => {
    const link = /^https?:\/\//.test(item.url) ? item.url : '';
    const tag = item.major ? '<span class="badge" title="根据公告标题关键词标记">重点</span>' : '';
    const label = tag + esc(item.title);
    const body = '<b>' + label + '</b><p>' + esc(item.date) + ' · ' + esc(item.source) + '</p>';
    return link ? '<a class="feed-item" target="_blank" rel="noopener noreferrer" href="' + esc(link) + '">' +
      body + '</a>' : '<div class="feed-item">' + body + '</div>';
  }).join('');
  $('detail-feed').scrollTop = 0;
}

function renderSeatDetails(entry) {
  const container = $('detail-feed');
  if (!entry?.listed) {
    container.innerHTML = '<div class="empty">当前归档无该股龙虎榜记录。</div>';
    return;
  }
  const annotated = (entry.reports || []).map(report => ({
    ...report, seats:entry.seatReports?.find(group => group.reason === report.reason)?.seats || [],
  }));
  const reasons = new Set(annotated.map(report => report.reason));
  const reports = [...annotated, ...(entry.seatReports || []).filter(report => !reasons.has(report.reason))];
  const amountText = n => '<span class="' + (n > 0 ? 'up' : n < 0 ? 'down' : '') + '">' + esc(money(n)) + '</span>';
  const tags = (entry.tags || []).map(tag=>'<span class="badge">'+esc(tag)+'</span>').join('');
  const institution = entry.institutionNet == null ? '' : '单日机构净额 ' + amountText(entry.institutionNet);
  const heading = tags || institution ? '<div class="seat-tags">'+tags+institution+'</div>' : '';
  const html = reports.map(report => {
    const totals = typeof report.net === 'number' || typeof report.buy === 'number' || typeof report.sell === 'number'
      ? '<p class="seat-totals">买入 '+esc(money(report.buy))+' · 卖出 '+esc(money(report.sell))+' · 净买 '+amountText(report.net)+'</p>' : '';
    const seats = report.seats?.length ? '<div class="overflow"><table class="seat-detail-table" aria-label="龙虎榜席位">' +
      '<thead><tr><th>席位</th><th>买入</th><th>卖出</th><th>净额</th></tr></thead><tbody>' +
      report.seats.map(seat=>'<tr><td>'+(seat.seatKey ? '<button class="seat-link" type="button" data-seat-key="'+
        esc(seat.seatKey)+'">'+esc(seat.name)+'</button><div class="seat-inline-tags">'+seatLabels(seat)+'</div>' : esc(seat.name))+
        '</td><td>'+esc(money(seat.buy))+'</td><td>'+
        esc(money(seat.sell))+'</td><td>'+amountText(seat.net)+'</td></tr>').join('')+'</tbody></table></div>'
      : '<p class="seat-totals">席位明细待补。</p>';
    return '<article class="seat-report"><h3>'+esc(report.reason || '上榜原因待补') +
      (report.multiday ? ' <span class="badge">多日累计</span>' : '')+'</h3>'+totals+seats+'</article>';
  }).join('');
  container.innerHTML = heading + (html || '<div class="empty">已确认上榜，披露详情待补。</div>');
  container.scrollTop = 0;
}
