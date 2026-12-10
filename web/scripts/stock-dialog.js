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
  clearTimeout(chartState.detailTimer);
  chartState.detailVersion++;
  clearTimeout(chartState.minuteTimer);
  stock = {...stock};
  data = {...data};
  if (served && data.intradayDay && data.intradayDay !== day) {
    delete data.intraday;
    delete data.intradayUpper;
    delete data.intradayDay;
  }
  stopChartDrag();
  Object.assign(chartState, {stock, data, day, detailContext:context, period:initialPeriod, feed, pointer:null,
    ranges:{}, averages:{}, hiddenAverages:new Set(), detailLoading:served && Boolean(day)});
  showStockFacts();
  if (!stockDialog.open) stockDialog.showModal();
  stockDialog.scrollTop = 0;
  showMarketChart();
  showFeed();
  $('detail-refresh').hidden = !served || !day;
  $('detail-refresh-status').textContent = '';
  if (served && day) updateStockDetail(stock, day);
}

function minuteCaption() {
  const {data, day} = chartState;
  return (data.intradayLive ? '今日盘中实时分时' : '历史归档分时') + '（' + (data.intradayDay || day) + '）';
}

function showStockFacts() {
  const {stock, data} = chartState;
  $('detail-title').textContent = stock.name || stock.code;
  const day = data.detailDay || stock.snapshotDay;
  $('detail-meta').textContent = [stock.code, stock.market, stock.industry && cleanIndustry(stock.industry),
    day ? day + ' 行情归档' : '', data.intradayDay ? minuteCaption() : ''].filter(Boolean).join(' · ');
  $('detail-quote').innerHTML = '<b>' + esc(price(stock.close)) + '</b><span>' + esc(pct(stock.change)) + '</span>';
  const m = data.metrics || {};
  const concepts = (stock.groups || []).filter(key => key.startsWith('concept:')).map(key => key.substring(8));
  const conceptNames = concepts.length ? concepts.slice(0,2).join('、') + (concepts.length > 2 ? ' +' + (concepts.length - 2) : '') :
    (day ? '暂无概念归档' : '—');
  const lhb = stock.lhb?.listed ? lhbLabel(stock.lhb) : stock.lhbKnown ? '未上榜' : day ? '待核验' : '—';
  const metrics = [
    ['换手率', metricNumber(stock.turnover ?? m.turnover, '%')], [data.intradayLive ? '成交额' : '收盘成交额', money(stock.amount)],
    ['流通市值', money(stock.floatCap)], ['行业', cleanIndustry(stock.industry)],
    ['概念', conceptNames], ['龙虎榜', lhb],
  ];
  const renderMetrics = rows => rows.map(([label, val]) =>
    '<div><small>' + esc(label) + '</small><strong>' +
    (label === '龙虎榜' && stock.lhb?.listed ? '<button type="button" class="seat-link" data-feed="lhb">'+esc(val)+'</button>' : esc(val)) +
    '</strong></div>').join('');
  $('detail-metrics').innerHTML = renderMetrics(metrics);
  const closedDays = data.klineLive ? data.day.slice(0, -1) : data.day || [];
  const amounts = closedDays.slice(-20).map(row => row[5]).filter(n => Number.isFinite(n) && n>0).sort((a,b) => a-b);
  const middle = Math.floor(amounts.length / 2);
  const medianAmount = amounts.length < 12 ? null : (amounts[middle] + amounts[Math.ceil(amounts.length / 2)-1]) / 2;
  const facts = stock.streak ? [['板位', rowLevel(stock)], ['收盘封单额', money(stock.sealAmount)], ['首封', stock.firstSeal || '待核验'],
    ['炸板', stock.openTimes ?? '待核验']] : [['板位', '未涨停'], ['20 日成交额中位数', money(stock.medianAmount20 ?? medianAmount)]];
  $('detail-data').innerHTML = facts.map(([label, val]) => '<span>' + esc(label) + '<b>' + esc(val) + '</b></span>').join('');
  $('detail-groups').textContent = concepts.length ? '相关概念 · ' + concepts.join('、') : '';
  const reason=stock.reasonOverlay || archivedReason(chartState.day,stock.symbol);
  $('detail-limit-reason').hidden=!reason;
  $('detail-limit-reason').innerHTML=reason?'<h3>涨停原因</h3>'+evidenceMarkup(reason,archivedReasonLookback(chartState.day)):'';
}

function mergeChartResponse(data, full = false) {
  for (const period of ['day','week','year']) {
    if (!Array.isArray(data[period])) continue;
    const range = chartState.ranges[period];
    const before = chartState.data[period]?.length || 0, after = data[period].length;
    if (range && before !== after) {
      if (!after) delete chartState.ranges[period];
      else {
        const count = Math.min(range.count, after);
        const start = range.start + range.count >= before ? after - count : Math.min(range.start, after - count);
        chartState.ranges[period] = {start, count};
      }
    }
    delete chartState.averages[period];
  }
  if (full || data.klineLive || data.klineLiveSkipped) {
    delete chartState.data.klineLive;
    delete chartState.data.klineLiveSkipped;
  }
  Object.assign(chartState.data, data);
}

async function updateStockDetail(stock, day, attempt = 0) {
  if (!stock || !day || chartState.stock !== stock || !stockDialog.open) return;
  clearTimeout(chartState.detailTimer);
  clearTimeout(chartState.minuteTimer);
  const version = ++chartState.detailVersion;
  const status = $('detail-refresh-status');
  let failed = false;
  try {
    const params = new URLSearchParams({symbol:stock.symbol, day});
    if (chartState.detailContext) params.set('context',chartState.detailContext);
    const response = await fetch('/stock-detail?' + params, {signal:AbortSignal.timeout(15000)});
    if (!response.ok) throw new Error('详情暂不可用');
    const data = await response.json();
    if (version !== chartState.detailVersion || !stockDialog.open) return;
    if (chartState.detailLoading || Object.keys(data).some(key => JSON.stringify(data[key]) !== JSON.stringify(chartState.data[key]))) {
      chartState.detailLoading = false;
      if (data.intradayLive && !data.intraday?.length && chartState.data.intradayDay === day && chartState.data.intraday?.length) {
        data.intraday = chartState.data.intraday;
        data.intradayUpper ??= chartState.data.intradayUpper;
        data.intradaySource = '上次成功读取的今日分时';
      }
      mergeChartResponse(data, true);
      if (data.stock) {
        const entry = {...stock};
        if (data.intradayLive && !['radar','sprite'].includes(chartState.detailContext))
          for (const key of ['close','change','upper','previous','amount']) delete stock[key];
        Object.assign(stock, data.stock);
        if (chartState.detailContext === 'radar') {
          for (const key of ['upper','close','change','amount','sealAmount','streak','openTimes','firstSeal']) {
            if (entry[key] != null) stock[key] = entry[key];
          }
        }
      }
      if (data.intradayLive && !data.intradayUpper && ['radar','sprite'].includes(chartState.detailContext))
        chartState.data.intradayUpper = stock.upper;
      if (data.stock || data.metrics) showStockFacts();
      showMarketChart();
      showFeed();
    }
  } catch {
    failed = true;
  }
  if (version !== chartState.detailVersion || !stockDialog.open) return;
  if (chartState.data.intradayRefresh) scheduleMinuteRefresh(stock, day, version);
  const needsRetry = failed || chartState.data.chartPending || chartState.data.adjustment !== '2' || !chartState.data.day?.length ||
    (['watch','catalyst','sprite'].includes(chartState.detailContext) &&
      (!Array.isArray(chartState.data.announcements) || !Array.isArray(chartState.data.news)));
  const wait = detailRetryDelays[attempt];
  status.textContent = needsRetry ? (wait ? '详情补档中' : '详情仍有缺项') : '';
  if (needsRetry && wait) chartState.detailTimer = setTimeout(() => updateStockDetail(stock, day, attempt + 1), wait);
  else if (chartState.detailLoading) {
    chartState.detailLoading = false;
    showMarketChart();
  }
}
function scheduleMinuteRefresh(stock, day, version) {
  const current = () => version === chartState.detailVersion && stockDialog.open;
  chartState.minuteTimer = setTimeout(async () => {
    if (!current()) return;
    if (!document.hidden) {
      const note = $('detail-refresh-status');
      try {
        const params = new URLSearchParams({symbol:stock.symbol, day, minutes:'1', klines:'1'});
        const response = await fetch('/stock-detail?' + params, {signal:AbortSignal.timeout(15000)});
        if (!current()) return;
        if (response.status === 400 || response.status === 404) chartState.data.intradayRefresh = false;
        if (!response.ok) throw Error();
        const result = await response.json();
        if (!current() || result.intradayDay !== day) return;
        if (result.archiveReady) {
          await updateStockDetail(stock, day);
          return;
        }
        chartState.data.intradayRefresh = result.intradayRefresh;
        if (!result.intraday?.length) {
          if (!result.klineLive && !result.klineLiveSkipped) throw Error();
          delete result.intraday;
        }
        if (result.intradayUpper == null) delete result.intradayUpper;
        mergeChartResponse(result);
        if (chartState.period === 'intraday' || result.day) showMarketChart();
        if (note.textContent.startsWith('分时刷新失败')) note.textContent = '';
      } catch {
        if (current()) note.textContent = chartState.data.intraday?.length ?
          '分时刷新失败 · 已保留上次分时' : '今日分时暂缺';
      }
    }
    if (current() && chartState.data.intradayRefresh) scheduleMinuteRefresh(stock, day, version);
  }, 18000);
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
      (chartState.data.sourceStatus?.[field]==='unavailable' ? '资讯来源暂不可用，可稍后刷新详情。' :
        rows ? '本次未查到可核验的相关条目。' : '此日期的资讯数据暂缺。') + '</div>';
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
    const seats = report.seats?.length ? '<div class="overflow seat-detail-scroll" tabindex="0" role="region" aria-label="龙虎榜席位金额"><table class="seat-detail-table" aria-label="龙虎榜席位">' +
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
