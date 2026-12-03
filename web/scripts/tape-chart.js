const tapeChart = {api:null,symbol:null,range:null,zero:null,row:null,readouts:new Map()};
const tapeStamp = (day,slot) => Date.parse(day+'T00:00:00+08:00')/1000 + Math.floor(slot)*60;
const percentFormat = value => value.toFixed(2)+'%';

function tapeVolumes(rows, minute, partial, at, base) {
  const volumes=rows.flatMap(([time,e],i)=>Number.isFinite(e.amount) ?
    [{time,value:e.amount,color:e.last >= (rows[i-1]?.[1].last ?? base) ? '#c4505e99' : '#13957d99'}]:[]);
  if (partial && Number.isFinite(partial.amount)) {
    const time=at(partial.slot);
    const lastClose=minute.filter(row=>row[0]<partial.slot).at(-1)?.[1] ?? base;
    const index=volumes.findIndex(row=>row.time===time);
    if (index>=0) volumes.splice(index,1);
    volumes.push({time,value:partial.amount,color:partial.price>=lastClose?'#c4505e99':'#13957d99'});
    volumes.sort((a,b)=>a.time-b.time);
  }
  return volumes;
}

function paintTapeChart() {
  if (!tapeCanvas || wb.page !== 'sprite') return;
  const row = wb.sprite?.rows?.find(item=>item.symbol===wb.symbol);
  const q = row?.quote;
  $('sprite-detail').disabled = !row;
  $('sprite-chart-title').textContent = row ? row.name + ' ' + row.code : '个股分时';
  $('sprite-chart-meta').textContent = row ? '昨收 ' + price(row.reference) + ' · ' + row.history + '/20 日完整历史' +
    (row.ready ? '' : ' · 同分钟基准待补') : '';
  $('sprite-last').textContent = q ? price(q.price) + '  ' + tapePercent(q.change) : '';
  $('sprite-last').className = q?.change >= 0 ? 'up' : 'down';
  const L=window.LightweightCharts;
  const {width,height} = tapeCanvas.getBoundingClientRect();
  if (!L || width<150 || height<100) return;
  const palette = chartPalette();
  const layout = {background:{type:L.ColorType.Solid,color:palette.card},textColor:palette.quiet};
  if (!tapeChart.api) {
    const api=L.createChart(tapeCanvas,{width,height,layout,
      leftPriceScale:{visible:true,scaleMargins:{top:.06,bottom:.36}},
      rightPriceScale:{visible:true,scaleMargins:{top:.06,bottom:.36}},
      timeScale:{timeVisible:true,secondsVisible:false,tickMarkFormatter:stamp=>tapeClock.format(stamp*1000).slice(0,5)},
      localization:{timeFormatter:stamp=>tapeClock.format(stamp*1000)},
      grid:{vertLines:{color:palette.line},horzLines:{color:palette.line}}});
    const priceOpts={priceScaleId:'left',priceLineVisible:false,lastValueVisible:false,
      autoscaleInfoProvider:()=>tapeChart.range ? {priceRange:tapeChart.range} : null};
    const amountOpts={priceScaleId:'amount',priceLineVisible:false,lastValueVisible:false,
      priceFormat:{type:'custom',formatter:money}};
    const priceSeries=api.addLineSeries({...priceOpts,color:palette.price,lineWidth:2});
    Object.assign(tapeChart,{api,priceSeries, vwap:api.addLineSeries({...priceOpts,color:palette.vwap,lineWidth:1}),
      index:api.addLineSeries({...priceOpts,color:palette.index,lineStyle:L.LineStyle.Dashed,lineWidth:1}),
      axis:api.addLineSeries({priceScaleId:'right',color:'rgba(0,0,0,0)',priceLineVisible:false,lastValueVisible:false,
        crosshairMarkerVisible:false,priceFormat:{type:'custom',formatter:percentFormat},
        autoscaleInfoProvider:()=>tapeChart.range && tapeChart.row ? {priceRange:{
          minValue:(tapeChart.range.minValue/tapeChart.row.reference-1)*100,
          maxValue:(tapeChart.range.maxValue/tapeChart.row.reference-1)*100}} : null}),
      volume:api.addHistogramSeries(amountOpts),
      median:api.addLineSeries({...amountOpts,color:palette.median,lineWidth:1})});
    api.priceScale('amount').applyOptions({scaleMargins:{top:.72,bottom:.02}});
    api.subscribeCrosshairMove(event=>showTapeReadout(tapeChart.readouts.get(event.time)));
  }
  const chart=tapeChart;
  chart.api.resize(width,height);
  chart.api.applyOptions({layout,grid:{vertLines:{color:palette.line},horzLines:{color:palette.line}}});
  chart.priceSeries.applyOptions({color:palette.price});
  chart.vwap.applyOptions({color:palette.vwap});
  chart.index.applyOptions({color:palette.index});
  chart.median.applyOptions({color:palette.median});
  const data=wb.chart;
  if (!row || !data || (!data.minute.length && !data.ticks.length) || !(row.reference>0)) {
    for (const series of [chart.priceSeries,chart.vwap,chart.index,chart.axis,chart.volume,chart.median]) series.setData([]);
    chart.priceSeries.setMarkers([]);
    if (chart.zero) { chart.priceSeries.removePriceLine(chart.zero); chart.zero=null; }
    $('sprite-chart-note').textContent = row ? '等待有效分时数据。' : '从观察池选择一只股票。';
    return;
  }
  const day=wb.sprite.day, base=row.reference;
  const at = slot => tapeStamp(day,slot);
  const points=new Map(data.minute.map(([slot,last,vwap,amount])=>[at(slot),{last,vwap,amount}]));
  for (const [slot,last,vwap] of data.ticks) {
    const time=at(slot), closed=points.get(time);
    points.set(time,{last:closed?.last ?? last,vwap:closed?.vwap ?? vwap,amount:closed?.amount});
  }
  const partial=data.openMinute;
  if (partial) points.set(at(partial.slot),{last:partial.price,vwap:partial.vwap,amount:partial.amount});
  const rows=[...points.entries()].filter(([,value])=>Number.isFinite(value.last)).sort((a,b)=>a[0]-b[0]);
  const index=data.index.map(([slot,change])=>({time:at(slot),value:base*(1+change/100)}));
  const excursions=[...rows.flatMap(([,e])=>[e.last,e.vwap]),...index.map(e=>e.value)]
    .filter(Number.isFinite).map(value=>Math.abs(value-base));
  const widthPrice=Math.max(base*.004,...excursions)*1.1;
  chart.range={minValue:base-widthPrice,maxValue:base+widthPrice};chart.row=row;
  chart.priceSeries.setData(rows.map(([time,e])=>({time,value:e.last})));
  chart.vwap.setData(rows.filter(([,e])=>Number.isFinite(e.vwap)).map(([time,e])=>({time,value:e.vwap})));
  chart.index.setData(index);
  chart.axis.setData(rows.map(([time,e])=>({time,value:(e.last/base-1)*100})));
  chart.volume.setData(tapeVolumes(rows,data.minute,partial,at,base));
  chart.median.setData(data.median.map(([slot,value])=>({time:at(slot),value})));
  chart.priceSeries.setMarkers(data.events.map(e=>({time:at(toSlot(e.time)),position:'aboveBar',color:palette.red,
    shape:e.kind==='分歧转一致'?'arrowUp':'circle',text:e.stage||e.kind})).sort((a,b)=>a.time-b.time));
  if (!chart.zero || chart.symbol!==row.symbol || chart.base!==base || chart.theme!==wb.theme) {
    if (chart.zero) chart.priceSeries.removePriceLine(chart.zero);
    chart.zero=chart.priceSeries.createPriceLine({price:base,color:palette.quiet,lineStyle:L.LineStyle.Dashed,
      lineWidth:1,axisLabelVisible:true,title:'昨收 0%'});
    chart.base=base;chart.theme=wb.theme;
  }
  const medians=new Map(data.median.map(([slot,amount])=>[at(slot),amount]));
  const indexByTime=new Map(data.index.map(([slot,value])=>[at(slot),value]));
  chart.readouts=new Map(rows.map(([time,e])=>[time,{...e,time,median:medians.get(time),index:indexByTime.get(time)}]));
  if (chart.symbol!==row.symbol || chart.day!==day) {chart.api.timeScale().fitContent();chart.symbol=row.symbol;chart.day=day;}
  showTapeReadout(chart.readouts.get(partial?at(partial.slot):rows.at(-1)?.[0]));
}

function showTapeReadout(row) {
  if (!row) return;
  $('sprite-chart-note').textContent=tapeClock.format(row.time*1000)+' · 价格 '+price(row.last)+' · VWAP '+price(row.vwap)+
    ' · 深成指 '+tapePercent(row.index)+' · 成交额 '+money(row.amount)+' · 同分钟基准 '+(row.median==null?'待补':money(row.median));
}

if (tapeCanvas) {
  $('sprite-detail').addEventListener('click', () => {
    const row = wb.sprite?.rows?.find(item=>item.symbol===wb.symbol);
    if (!row) return;
    const archived = data.find(session=>session.date===wb.sprite.poolSource);
    if (!detail(row.symbol, 'lhb', archived || null, 'day')) {
      openStockDetail({...row, groups:row.tags.map(tag=>tag.sector), close:row.quote?.price ?? row.reference,
        change:row.quote?.change, upper:row.quote?.upper}, {}, wb.sprite.poolSource, 'lhb', 'day');
    }
  });
  $('sprite-sound').addEventListener('click', async () => {
    const button = $('sprite-sound'), Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) { button.disabled=true; return; }
    tapeSound.enabled=!tapeSound.enabled;
    if (tapeSound.enabled) {
      try {
        tapeSound.context ||= new Audio();
        await tapeSound.context.resume();
      } catch { tapeSound.enabled=false; }
    }
    button.setAttribute('aria-pressed',tapeSound.enabled);
    button.textContent=tapeSound.enabled?'提示音开':'提示音关';
  });
  $('sprite-sort').addEventListener('change', () => { if (wb.sprite) paintTapeLists(); });
  for (const id of ['sprite-stocks','sprite-events','sprite-auction']) $(id).addEventListener('click', event => {
    const stock=event.target.closest('[data-tape-stock]');
    if (!stock) return;
    wb.symbol=stock.dataset.tapeStock; wb.chart=null;
    paintTapeLists();paintTapeChart();refreshTapeChart();
  });
  new ResizeObserver(paintTapeChart).observe(tapeCanvas);
}
