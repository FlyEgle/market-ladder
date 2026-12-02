const stockDialog = $('detail');
const canvas = $('stock-chart');
const chartState = {stock:null, data:{}, period:'intraday', feed:'notices', pointer:null, geometry:null, ranges:{}, drag:null, averages:{}, hiddenAverages:new Set()};
const prices = {gain:'#ca4150', loss:'#088171', line:'#265789', average:'#ac7422', label:'#5f728b'};
const recentBars = {day:90, week:32, year:10};
const zoomButtons = [...$('chart-zoom').querySelectorAll('[data-zoom]')];
const averageColors = {5:'#ad6600', 10:'#7840b2', 20:'#1264bb', 30:'#06745b', 60:'#3e4758'};
const averagePeriods = Object.keys(averageColors);
const averageLegend = $('chart-ma');
averageLegend.innerHTML = averagePeriods.map(period => '<button type="button" data-ma="' + period +
  '" style="--ma-color:' + averageColors[period] + '" aria-pressed="true"><b>MA' + period +
  '</b><span class="ma-value">—</span></button>').join('');
const averageButtons = [...averageLegend.children];

function metricNumber(value, unit='') {
  return typeof value === 'number' ? value.toFixed(2) + unit : '—';
}

function openStockDetail(stock, data) {
  stopChartDrag();
  Object.assign(chartState, {stock, data, period:'intraday', feed:'notices', pointer:null, ranges:{}, averages:{}, hiddenAverages:new Set()});
  $('detail-title').textContent = stock.name;
  $('detail-meta').textContent = [stock.code, stock.market, cleanIndustry(stock.industry)].join(' · ');
  $('detail-quote').innerHTML = '<b>' + esc(price(stock.close)) + '</b><span>' + esc(pct(stock.change)) + '</span>';
  const m = data.metrics || {};
  const concepts = stock.groups.filter(key => key.startsWith('concept:')).map(key => key.substring(8));
  const metrics = [
    ['当日换手率', metricNumber(stock.turnover ?? m.turnover, '%')], ['收盘封单额', money(stock.sealAmount)],
    ['收盘成交额', money(stock.amount)], ['涨停价', price(stock.upper)],
    ['量比', metricNumber(stock.activity, '×')], ['概念共振', concepts.length ? concepts.length + ' 个概念' : '—'],
  ];
  const finance = [
    ['市盈率 TTM', metricNumber(m.pe, '×')], ['市净率', metricNumber(m.pb, '×')],
    ['市销率 TTM', metricNumber(m.ps, '×')],
    ['ROE', metricNumber(typeof m.roe === 'number' ? m.roe * 100 : null, '%')],
    ['销售净利率', metricNumber(typeof m.margin === 'number' ? m.margin * 100 : null, '%')],
    ['每股收益 TTM', metricNumber(m.eps, ' 元')], ['净利润', money(stock.profit)],
    ['估值日期', m.date || '—'], ['财报期末', m.report || stock.report || '—'],
  ];
  const renderMetrics = rows => rows.map(([label, val]) =>
    '<div><small>' + esc(label) + '</small><strong>' + esc(val) + '</strong></div>').join('');
  $('detail-metrics').innerHTML = renderMetrics(metrics);
  $('detail-finance').innerHTML = renderMetrics(finance);
  $('detail-finance').parentElement.open = false;
  const facts = stock.streak ? [['板位', rowLevel(stock)], ['首封', stock.firstSeal || '待核验'],
    ['炸板', stock.openTimes ?? '待核验']] : [['板位', '未涨停'], ['20 日成交额中位数', money(stock.medianAmount20)]];
  $('detail-data').innerHTML = facts.map(([label, val]) => '<span>' + esc(label) + '<b>' + esc(val) + '</b></span>').join('');
  $('detail-groups').textContent = concepts.length ? '相关概念 · ' + concepts.join('、') : '';
  stockDialog.showModal();
  stockDialog.scrollTop = 0;
  showMarketChart();
  showFeed();
}

function showFeed() {
  $('feed-types').querySelectorAll('[data-feed]').forEach(button =>
    button.setAttribute('aria-pressed', button.dataset.feed === chartState.feed));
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

function minutesFromOpen(stamp) {
  const mins = Number(stamp.slice(0,2)) * 60 + Number(stamp.slice(2));
  return mins < 780 ? mins - 570 : mins - 659;
}
const timeLabel = (time) => time.slice(0,2) + ':' + time.slice(2);
const barDate = (stamp, period) => period === 'year' ? stamp.slice(0,4) : stamp.slice(5);
const allChartRows = () => chartState.data[chartState.period] || [];
const isKline = () => chartState.period !== 'intraday';
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const minimumBars = (total) => Math.min(total, 5);

function chartRange(total) {
  const period = chartState.period;
  if (!isKline()) return {start:0, count:total};
  const count = Math.min(recentBars[period], total);
  return chartState.ranges[period] ?? {start:total-count, count};
}

function chartRows() {
  const rows = allChartRows();
  if (!isKline()) return rows;
  const {start,count} = chartRange(rows.length);
  return rows.slice(start, start+count);
}

function chartAverages() {
  const period = chartState.period;
  if (!chartState.averages[period]) {
    const closes = allChartRows().map(row => row[4]);
    chartState.averages[period] = chartState.data.movingAverages?.[period] || Object.fromEntries(averagePeriods.map(window => [window,
      closes.map((_,index) => index + 1 < Number(window) ? null :
        closes.slice(index + 1 - Number(window), index + 1).reduce((sum, close) => sum + close, 0) / Number(window)),
    ]));
  }
  return chartState.averages[period];
}

function showChartRange() {
  const rows = allChartRows();
  const total = rows.length;
  const visible = isKline() && total > 0;
  $('chart-zoom').hidden = !visible;
  canvas.classList.toggle('is-pannable', visible && chartRange(total).count < total);
  if (!visible) return;
  const {start,count} = chartRange(total);
  const dateLabel = (stamp) => chartState.period === 'year' ? stamp.slice(0,4) : stamp;
  $('chart-range').textContent = dateLabel(rows[start][0]) + ' 至 ' + dateLabel(rows[start+count-1][0]) +
    ' · ' + count + ' / ' + total + ' 根';
  for (const button of zoomButtons) {
    button.disabled = button.dataset.zoom === 'in' ? count <= minimumBars(total) : count === total;
  }
}

function setChartRange(start, count) {
  const total = allChartRows().length;
  if (!isKline() || !total) return;
  const next = {start:clamp(Math.round(start), 0, total-count), count};
  const current = chartRange(total);
  if (current.start === next.start && current.count === next.count) return;
  chartState.ranges[chartState.period] = next;
  chartState.pointer = null;
  showChartRange();
  paintMarketChart();
}

function zoomChart(factor, anchor = 1) {
  const total = allChartRows().length;
  if (!isKline() || !total) return;
  const {start,count} = chartRange(total);
  const rounded = factor < 1 ? Math.floor(count*factor) : Math.ceil(count*factor);
  const nextCount = clamp(rounded, minimumBars(total), total);
  setChartRange(start + (count-nextCount)*anchor, nextCount);
}

function stopChartDrag(event) {
  const drag = chartState.drag;
  if (!drag || (event && event.pointerId !== drag.id)) return;
  chartState.drag = null;
  canvas.classList.remove('is-dragging');
  if (canvas.hasPointerCapture(drag.id)) canvas.releasePointerCapture(drag.id);
}

function showMarketChart() {
  const points = chartRows();
  const period = chartState.period;
  $('detail-periods').querySelectorAll('[data-chart]').forEach(button =>
    button.setAttribute('aria-pressed', button.dataset.chart === period));
  canvas.hidden = !points.length;
  canvas.setAttribute('aria-label', isKline() ? 'K 线图，滚轮或加减键缩放，拖拽或按 Shift 与方向键平移' :
    '分时图，方向键可查看数值');
  $('chart-empty').hidden = Boolean(points.length);
  averageLegend.hidden = !isKline() || !points.length;
  if (!averageLegend.hidden) {
    const unit = {day:'交易日',week:'周',year:'年'}[period];
    const averages = chartAverages();
    for (const button of averageButtons) {
      const key = button.dataset.ma;
      button.title = '最近 ' + key + ' 个' + unit + '收盘价的简单平均' +
        (averages[key]?.some(Number.isFinite) ? '，点击显示或隐藏' : '，历史根数不足');
      button.setAttribute('aria-pressed', !chartState.hiddenAverages.has(key));
    }
  }
  $('chart-empty').textContent = '该交易日的' + ({intraday:'分时',day:'日 K',week:'周 K',year:'年 K'}[period]) + '数据暂缺。';
  $('chart-note').textContent = !points.length ? '' : period === 'intraday' ?
    '腾讯分时 · 蓝线价格 · 金线均价（可核验时） · 下图为每分钟成交额' :
    '滚轮缩放 · 左右拖拽 · BaoStock 不复权 · 均线按当前 K 线周期计算' +
    (period === 'year' ? ' · 本年截至复盘日' : '');
  showChartRange();
  paintMarketChart();
}

function drawStroke(ctx, points, coordinate, style, width) {
  ctx.strokeStyle = style;
  ctx.lineWidth = width;
  ctx.beginPath();
  let started = false;
  for (let i = 0; i < points.length; i++) {
    const pair = coordinate(points[i], i);
    if (!pair) {
      started = false;
      continue;
    }
    if (started) ctx.lineTo(...pair);
    else ctx.moveTo(...pair);
    started = true;
  }
  ctx.stroke();
}

function paintMarketChart() {
  const rows = chartRows();
  if (!rows.length || !stockDialog.open) {
    chartState.geometry = null;
    $('chart-readout').textContent = '';
    return;
  }
  const {width,height} = canvas.getBoundingClientRect();
  if (width < 100 || height < 100) return;
  const ratio = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  const ctx = canvas.getContext('2d');
  ctx.setTransform(ratio,0,0,ratio,0,0);
  ctx.clearRect(0,0,width,height);
  const intraday = chartState.period === 'intraday';
  const averages = intraday ? null : chartAverages();
  const rangeStart = intraday ? 0 : chartRange(allChartRows().length).start;
  const visibleAverages = intraday ? [] : averagePeriods.filter(key => !chartState.hiddenAverages.has(key));
  const left = width < 370 ? 46 : 52, right = width - 12, top = 11;
  const volumeBottom = height - 22, priceBottom = Math.round(height * .73), volumeTop = priceBottom + 13;
  const getX = (row, index) => intraday ? left + minutesFromOpen(row[0]) / 241 * (right-left) :
    left + (index + .5) / rows.length * (right-left);
  const priceValues = intraday ?
    [...rows.flatMap(row => [row[1],row[2]]), chartState.stock.upper] : rows.flatMap(row => [row[2],row[3]]);
  for (const key of visibleAverages) priceValues.push(...(averages[key] || []).slice(rangeStart, rangeStart + rows.length));
  const valid = priceValues.filter(Number.isFinite);
  const min = Math.min(...valid), max = Math.max(...valid);
  const pad = Math.max((max-min)*.10, max*.003, .025);
  const bottom = Math.max(0, min-pad), topPrice = max+pad;
  const y = (n) => top + (topPrice-n) / (topPrice-bottom) * (priceBottom-top);
  const getAmount = (row) => row[intraday ? 3 : 5];
  const maximumAmount = Math.max(1,...rows.map(getAmount).filter(Number.isFinite));
  const vHeight = (n) => n / maximumAmount * (volumeBottom-volumeTop);

  const theme = getComputedStyle(document.documentElement);
  const gridColor = theme.getPropertyValue('--line').trim();
  const labelColor = theme.getPropertyValue('--quiet').trim();
  ctx.font = '11px system-ui, sans-serif';
  ctx.lineWidth = 1;
  ctx.textAlign = 'right';
  ctx.textBaseline = 'middle';
  for (let i=0;i<5;i++) {
    const grid = top+(priceBottom-top)*i/4;
    const tick = topPrice-(topPrice-bottom)*i/4;
    ctx.strokeStyle = gridColor;
    ctx.beginPath(); ctx.moveTo(left,grid); ctx.lineTo(right,grid); ctx.stroke();
    ctx.fillStyle = labelColor; ctx.fillText(tick.toFixed(2),left-6,grid);
  }
  ctx.fillStyle = labelColor;
  ctx.fillText('成交额',left-6,volumeTop+8);
  ctx.strokeStyle = gridColor;
  ctx.beginPath(); ctx.moveTo(left,volumeBottom); ctx.lineTo(right,volumeBottom); ctx.stroke();
  ctx.textAlign = 'center'; ctx.textBaseline = 'top';
  if (intraday) {
    for (const [fraction,label] of [[.04,'09:30'],[.5,'11:30 / 13:00'],[.96,'15:00']]) {
      ctx.fillText(label,left+fraction*(right-left),volumeBottom+5);
    }
  } else {
    const end = rows.length-1;
    const ticks = new Set([0,Math.round(end/3),Math.round(end*2/3),end]);
    for (const index of ticks) {
      const x = Math.max(left+12,Math.min(right-13,getX(rows[index],index)));
      ctx.fillText(barDate(rows[index][0],chartState.period),x,volumeBottom+5);
    }
  }

  const candleWidth = Math.max(1,Math.min(13,(right-left)/rows.length*.63));
  rows.forEach((row,index) => {
    const x = getX(row,index);
    const up = intraday ? row[1] >= (rows[index-1]?.[1] ?? row[1]) : row[4] >= row[1];
    const color = up ? prices.gain : prices.loss;
    const amount = getAmount(row);
    if (amount !== null && amount > 0) {
      ctx.fillStyle = up ? '#e5a1a7' : '#8ac7b8';
      const volumeWidth = intraday ? Math.max(1,(right-left)/240*.82) : candleWidth;
      ctx.fillRect(x-volumeWidth/2,volumeBottom-vHeight(amount),volumeWidth,vHeight(amount));
    }
    if (!intraday) {
      ctx.strokeStyle = color; ctx.fillStyle = color;
      ctx.beginPath(); ctx.moveTo(x,y(row[2])); ctx.lineTo(x,y(row[3])); ctx.stroke();
      const o = y(row[1]), c = y(row[4]);
      ctx.fillRect(x-candleWidth/2,Math.min(o,c),candleWidth,Math.max(1.2,Math.abs(o-c)));
    }
  });
  if (intraday) {
    ctx.setLineDash([3,4]);
    ctx.strokeStyle = '#cc7b82';
    const upper = y(chartState.stock.upper);
    ctx.beginPath(); ctx.moveTo(left,upper); ctx.lineTo(right,upper); ctx.stroke();
    ctx.setLineDash([]);
    drawStroke(ctx,rows,(row,i) => row[2] === null ? null : [getX(row,i),y(row[2])],prices.average,1.25);
    drawStroke(ctx,rows,(row,i) => [getX(row,i),y(row[1])],prices.line,1.6);
  } else {
    for (const key of visibleAverages) {
      const points = rows.map((row,i) => {
        const average = averages[key]?.[rangeStart + i];
        return Number.isFinite(average) ? [getX(row,i), y(average)] : null;
      });
      const validPoints = points.filter(Boolean);
      if (validPoints.length === 1) {
        ctx.fillStyle = averageColors[key];
        ctx.beginPath(); ctx.arc(...validPoints[0],2,0,Math.PI*2); ctx.fill();
      } else drawStroke(ctx,points,point => point,averageColors[key],1.35);
    }
  }

  chartState.geometry = {left,right,getX};
  const index = chartState.pointer ?? rows.length-1;
  const hit = rows[index];
  if (chartState.pointer !== null && hit) {
    const x = getX(hit,index), markY = y(hit[intraday ? 1 : 4]);
    ctx.strokeStyle = '#8a9db6';
    ctx.setLineDash([3,3]);
    ctx.beginPath(); ctx.moveTo(x,top); ctx.lineTo(x,volumeBottom); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = prices.line;
    ctx.beginPath(); ctx.arc(x,markY,3,0,Math.PI*2); ctx.fill();
  }
  if (hit) {
    $('chart-readout').textContent = intraday ?
      timeLabel(hit[0]) + '  价格 ' + price(hit[1]) + '  均价 ' + price(hit[2]) + '  成交额 ' + money(hit[3]) :
      hit[0] + '  开 ' + price(hit[1]) + '  高 ' + price(hit[2]) + '  低 ' + price(hit[3]) +
      '  收 ' + price(hit[4]) + '  成交额 ' + money(hit[5]);
    if (!intraday) for (const button of averageButtons) {
      button.lastElementChild.textContent = price(averages[button.dataset.ma]?.[rangeStart + index]);
    }
  }
}
canvas.addEventListener('wheel', (event) => {
  const g = chartState.geometry;
  if (!isKline() || !g || !event.deltaY) return;
  event.preventDefault();
  const x = event.clientX - canvas.getBoundingClientRect().left;
  const anchor = clamp((x-g.left)/(g.right-g.left), 0, 1);
  const scale = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 160 : 1;
  zoomChart(Math.exp(clamp(event.deltaY*scale, -150, 150)*.003), anchor);
}, {passive:false});
canvas.addEventListener('pointerdown', (event) => {
  const g = chartState.geometry;
  if (!isKline() || !g || !event.isPrimary || event.button !== 0) return;
  const total = allChartRows().length;
  const {start,count} = chartRange(total);
  if (count >= total) return;
  chartState.drag = {id:event.pointerId, x:event.clientX, start, count, pixelsPerBar:(g.right-g.left)/count};
  canvas.setPointerCapture(event.pointerId);
});
canvas.addEventListener('pointermove', (event) => {
  const drag = chartState.drag;
  if (drag && event.pointerId === drag.id) {
    const dx = event.clientX-drag.x;
    if (Math.abs(dx) >= 3 || canvas.classList.contains('is-dragging')) {
      canvas.classList.add('is-dragging');
      setChartRange(drag.start - dx/drag.pixelsPerBar, drag.count);
    }
    return;
  }
  const rows = chartRows();
  const g = chartState.geometry;
  if (!g || !rows.length) return;
  const x = event.clientX - canvas.getBoundingClientRect().left;
  let hit = 0, distance = Infinity;
  rows.forEach((row,index) => {
    const gap = Math.abs(g.getX(row,index)-x);
    if (gap < distance) { distance = gap; hit = index; }
  });
  if (chartState.pointer !== hit) {
    chartState.pointer = hit;
    paintMarketChart();
  }
});
for (const type of ['pointerup','pointercancel','lostpointercapture']) canvas.addEventListener(type, stopChartDrag);
canvas.addEventListener('pointerleave', () => {
  chartState.pointer = null;
  paintMarketChart();
});
canvas.addEventListener('keydown', (event) => {
  if (isKline() && ['+','=','-','_'].includes(event.key)) {
    event.preventDefault();
    zoomChart(event.key === '+' || event.key === '=' ? .78 : 1.28);
    return;
  }
  if (isKline() && event.shiftKey && ['ArrowLeft','ArrowRight'].includes(event.key)) {
    event.preventDefault();
    const {start,count} = chartRange(allChartRows().length);
    const step = Math.max(1, Math.round(count/5));
    setChartRange(start + (event.key === 'ArrowLeft' ? -step : step), count);
    return;
  }
  if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
  const rows = chartRows();
  if (!rows.length) return;
  event.preventDefault();
  const last = rows.length-1;
  if (event.key === 'Home' || event.key === 'End') chartState.pointer = event.key === 'Home' ? 0 : last;
  else chartState.pointer = Math.min(last,Math.max(0,(chartState.pointer ?? last) + (event.key === 'ArrowLeft' ? -1 : 1)));
  paintMarketChart();
});
new ResizeObserver(() => paintMarketChart()).observe(canvas);
stockDialog.addEventListener('close', () => stopChartDrag());

stockDialog.addEventListener('click', (event) => {
  const button = event.target.closest('button');
  if (button?.dataset.chart) {
    stopChartDrag();
    chartState.period = button.dataset.chart;
    chartState.pointer = null;
    showMarketChart();
  }
  if (button?.dataset.feed) {
    chartState.feed = button.dataset.feed;
    showFeed();
  }
  if (button?.dataset.ma) {
    const key = button.dataset.ma;
    if (chartState.hiddenAverages.has(key)) chartState.hiddenAverages.delete(key);
    else chartState.hiddenAverages.add(key);
    button.setAttribute('aria-pressed', !chartState.hiddenAverages.has(key));
    paintMarketChart();
  }
  if (button?.dataset.zoom === 'in') zoomChart(.78);
  if (button?.dataset.zoom === 'out') zoomChart(1.28);
  if (button?.dataset.zoom === 'all') setChartRange(0, allChartRows().length);
});
