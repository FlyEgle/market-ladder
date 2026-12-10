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
  const chartDay = chartState.data.chartDay || chartState.data.day?.at(-1)?.[0];
  const adjustmentSource = chartState.data.adjustment!=='2' ? '旧归档未复权' :
    chartState.data.dailySource==='腾讯前复权' ? '腾讯前复权 · 部分成交额待补' : 'BaoStock 前复权';
  $('chart-empty').textContent = chartState.detailLoading ? '正在读取个股行情…' :
    period === 'intraday' && chartState.data.intradayLive ? '今日分时暂缺' : '该交易日的' + ({intraday:'分时',day:'日 K ',week:'周 K ',year:'年 K '}[period]) + '数据暂缺。';
  $('chart-note').textContent = period === 'intraday' && chartState.detailLoading && !points.length ? '' : period === 'intraday' ?
    [minuteCaption(), chartState.data.intradayLive && chartState.data.intradaySource,
      '价格线 · 金线均价（可核验时） · 下图为每分钟成交额'].filter(Boolean).join(' · ') :
    [chartState.data.klineLive && '含今日盘中动态 K 线（未收盘）',
      chartState.data.klineLiveSkipped, chartState.data.klineLive ? '历史段为 ' + adjustmentSource : adjustmentSource,
      '滚轮缩放 · 左右拖拽'].filter(Boolean).join(' · ') +
    ' · 均线按当前 K 线周期计算' +
    (chartDay ? ' · 截至 ' + chartDay : '');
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

function chartAmountCeiling(rows, intraday) {
  const field = intraday ? 3 : 5;
  const continuous = intraday ? rows.filter(row=>!['0930','1500'].includes(row[0])) : rows;
  const positive = continuous.map(row=>row[field]).filter(amount=>Number.isFinite(amount) && amount>0);
  return Math.max(1,...(positive.length?positive:rows.map(row=>row[field]).filter(Number.isFinite)));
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
  const {intradayDay, detailDay} = chartState.data;
  const upper = 'intradayUpper' in chartState.data ? chartState.data.intradayUpper :
    (!intradayDay || !detailDay || intradayDay === detailDay ? chartState.stock.upper : null);
  const averages = intraday ? null : chartAverages();
  const rangeStart = intraday ? 0 : chartRange(allChartRows().length).start;
  const visibleAverages = intraday ? [] : averagePeriods.filter(key => !chartState.hiddenAverages.has(key));
  const left = width < 370 ? 46 : 52, right = width - 12, top = 11;
  const volumeBottom = height - 22, priceBottom = Math.round(height * .73), volumeTop = priceBottom + 13;
  const getX = (row, index) => intraday ? left + minutesFromOpen(row[0]) / 241 * (right-left) :
    left + (index + .5) / rows.length * (right-left);
  const priceValues = intraday ?
    [...rows.flatMap(row => [row[1],row[2]]), upper] : rows.flatMap(row => [row[2],row[3]]);
  for (const key of visibleAverages) priceValues.push(...(averages[key] || []).slice(rangeStart, rangeStart + rows.length));
  const valid = priceValues.filter(Number.isFinite);
  const min = Math.min(...valid), max = Math.max(...valid);
  const pad = Math.max((max-min)*.10, max*.003, .025);
  const bottom = Math.max(0, min-pad), topPrice = max+pad;
  const y = (n) => top + (topPrice-n) / (topPrice-bottom) * (priceBottom-top);
  const getAmount = (row) => row[intraday ? 3 : 5];
  const maximumAmount = chartAmountCeiling(rows,intraday);
  const vHeight = (n) => Math.min(n / maximumAmount,1) * (volumeBottom-volumeTop);

  const theme = getComputedStyle(document.documentElement);
  const color = key => theme.getPropertyValue(key).trim();
  const gridColor = color('--grid'), labelColor = color('--quiet');
  const prices = {gain:color('--red'), loss:color('--green'), line:color('--tape-price'), average:color('--tape-vwap')};
  const cardColor = color('--card');
  ctx.font = '11px ' + theme.fontFamily;
  ctx.lineWidth = 1;
  ctx.textAlign = 'right';
  ctx.textBaseline = 'middle';
  if (intraday) {
    const wash = ctx.createLinearGradient(0,top,0,priceBottom);
    if (wash) {
      wash.addColorStop(0,color('--tape-area-top'));
      wash.addColorStop(1,color('--tape-area-bot'));
      ctx.fillStyle = wash;
      ctx.beginPath();
      ctx.moveTo(getX(rows[0],0),priceBottom);
      rows.forEach((row,i) => ctx.lineTo(getX(row,i),y(row[1])));
      ctx.lineTo(getX(rows.at(-1),rows.length-1),priceBottom);
      ctx.closePath();
      ctx.fill();
    }
  }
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
    const candleColor = up ? prices.gain : prices.loss;
    const amount = getAmount(row);
    if (amount !== null && amount > 0) {
      ctx.fillStyle = color(up ? '--chart-volume-up' : '--chart-volume-down');
      const volumeWidth = intraday ? Math.max(1,(right-left)/240*.82) : candleWidth;
      ctx.fillRect(x-volumeWidth/2,volumeBottom-vHeight(amount),volumeWidth,vHeight(amount));
    }
    if (!intraday) {
      ctx.strokeStyle = candleColor;
      ctx.fillStyle = up ? cardColor : prices.loss;
      ctx.beginPath(); ctx.moveTo(x,y(row[2])); ctx.lineTo(x,y(row[3])); ctx.stroke();
      const o = y(row[1]), c = y(row[4]);
      const bodyX = x-candleWidth/2, bodyY = Math.min(o,c), bodyHeight = Math.max(1.2,Math.abs(o-c));
      ctx.fillRect(bodyX,bodyY,candleWidth,bodyHeight);
      if (up) ctx.strokeRect(bodyX,bodyY,candleWidth,bodyHeight);
    }
  });
  if (intraday) {
    if (Number.isFinite(upper)) {
      ctx.setLineDash([3,4]);
      ctx.strokeStyle = color('--chart-limit');
      const limitY = y(upper);
      ctx.beginPath(); ctx.moveTo(left,limitY); ctx.lineTo(right,limitY); ctx.stroke();
      ctx.setLineDash([]);
    }
    drawStroke(ctx,rows,(row,i) => row[2] === null ? null : [getX(row,i),y(row[2])],prices.average,1.25);
    drawStroke(ctx,rows,(row,i) => [getX(row,i),y(row[1])],prices.line,1.6);
  } else {
    for (const key of visibleAverages) {
      const maColor = color('--ma-' + key);
      const points = rows.map((row,i) => {
        const average = averages[key]?.[rangeStart + i];
        return Number.isFinite(average) ? [getX(row,i), y(average)] : null;
      });
      const validPoints = points.filter(Boolean);
      if (validPoints.length === 1) {
        ctx.fillStyle = maColor;
        ctx.beginPath(); ctx.arc(...validPoints[0],2,0,Math.PI*2); ctx.fill();
      } else drawStroke(ctx,points,point => point,maColor,1.35);
    }
  }

  chartState.geometry = {left,right,getX};
  const index = chartState.pointer ?? rows.length-1;
  const hit = rows[index];
  if (chartState.pointer !== null && hit) {
    const x = getX(hit,index), markY = y(hit[intraday ? 1 : 4]);
    ctx.strokeStyle = color('--chart-crosshair');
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
stockDialog.addEventListener('close', () => {
  clearTimeout(chartState.detailTimer);
  clearTimeout(chartState.minuteTimer);
  chartState.detailVersion++;
  stopChartDrag();
});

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
