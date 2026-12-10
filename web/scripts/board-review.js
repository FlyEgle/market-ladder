// Archive-only research views. Stock detail and filtering use the selected day's local payload.
const missingReasonKey = 'status:missing';
const archivedReasonLookback=day=>data.find(frame=>frame.date===day)?.limitReasons?.lookback;
const archivedReason=(day,symbol)=>data.find(frame=>frame.date===day)?.limitReasons?.bySymbol?.[symbol];
const reviewClock = new Intl.DateTimeFormat('en-GB', {
  timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'
});
function formatReviewTime(value, reference=Date.now()) {
  if (value == null || value === '') return '';
  let instant=value;
  if (typeof value==='string') {
    // Old local archives omit the offset; interpret these timestamps on the exchange clock.
    const normalized=value.trim().replace(' ','T').replace(/(\.\d{3})\d+/, '$1');
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$/i.test(normalized)) return '';
    instant=/Z$|[+-]\d{2}:?\d{2}$/i.test(normalized)?normalized:normalized+'+08:00';
  }
  const date=new Date(instant), referenceDate=new Date(reference);
  if (!Number.isFinite(date.valueOf()) || !Number.isFinite(referenceDate.valueOf())) return '';
  const parts=Object.fromEntries(reviewClock.formatToParts(date).map(p=>[p.type,p.value]));
  const year=reviewClock.formatToParts(referenceDate).find(p=>p.type==='year').value;
  return (parts.year===year?'':parts.year+'-')+parts.month+'-'+parts.day+' '+parts.hour+':'+parts.minute;
}
function recentLimitLabel(lookback) {
  return Number.isSafeInteger(lookback) && lookback>0 ? '近 '+lookback+' 日未涨停' : '近期未涨停';
}
const reasonText = (row,lookback) => row?.tags?.join('、') || (row?.status==='no_recent_limit' ? recentLimitLabel(lookback) : '原因缺档 · 来源未覆盖');
function reasonBadge(row,lookback) {
  return '<span class="research-label" data-tone="'+(row?.tags?.length?'official':'quiet')+'">'+esc(reasonText(row,lookback))+'</span>';
}
function manualReasonNotes(notes) {
  return served ? (notes || []).map(note=>'<p class="local-reason"><b>手工导入 · '+esc(note.sourceLabel)+'</b> '+
    [note.day,note.theme,note.reason,note.summary,note.stage,formatReviewTime(note.updatedAt)].filter(Boolean).map(esc).join(' · ')+'</p>').join('') : '';
}
function evidenceMarkup(row,lookback,bodyMarkup) {
  if (!row) return '';
  const meta=[row.recentLimitDay || row.date,row.boardType,row.source,formatReviewTime(row.capturedAt)].filter(Boolean);
  return reasonBadge(row,lookback)+(bodyMarkup ?? (row.summary?'<p>'+esc(row.summary)+'</p>':''))+
    (meta.length?'<small>'+meta.map(esc).join(' · ')+'</small>':'')+manualReasonNotes(row.manualNotes);
}
function matchArchiveGroup(stock,key,session) {
  if (!key) return true;
  const info=session?.limitReasons?.bySymbol?.[stock.symbol];
  if (key===missingReasonKey) return info?.reasonStatus==='missing';
  if (key.startsWith('reason:')) return Boolean(info?.tags?.includes(key.slice('reason:'.length)));
  return Boolean(stock.groups?.includes(key));
}
function reasonRankings(session) {
  const report=session?.limitReasons, rows=report?.groups || [];
  const missing=report?.missing ? [{key:missingReasonKey,name:'原因缺档 · 来源未覆盖',count:report.missing}] : [];
  return [...rows,...missing];
}
function showReasonRanking(report,rows) {
  if (!report) return '<div class="empty">该交易日暂无涨停原因归档。</div>';
  if (!rows.length) return '<div class="empty">该日没有可聚合的确认涨停股。</div>';
  return '<div class="reason-rank-head"><span>涨停原因</span><span>涨停 / 有效</span><span>最高板 · 领涨股</span></div>'+
    rows.map(row=>'<button type="button" class="reason-rank" data-group="'+esc(row.key)+'" aria-pressed="'+(state.group===row.key)+'">'+
      '<strong>'+esc(row.name)+'</strong><b>'+esc(row.count)+' / '+esc(row.effective??'—')+'</b><span>'+
      (row.leader?esc(row.height)+'板 · '+esc(row.leader.name):'—')+'</span></button>').join('');
}
function showReasonSelection(session,row,reasonMode) {
  const host=$('reason-lookback'), r=session?.limitReasons;
  const history=(r?.conceptHistory?.[row?.key] || []).map(index=>r.history[index]).filter(Boolean);
  const details=reasonMode && row && row.key!==missingReasonKey;
  host.hidden=!r || !row || (!details && state.kind!=='concept');
  if (host.hidden) {host.innerHTML='';return;}
  if (details) {
    const types=Object.entries(row.boardTypes || {}).map(([k,v])=>esc(k)+' '+esc(v));
    host.innerHTML='<small>'+[...types,'成交额 '+esc(money(row.amount)),'收盘封单 '+esc(money(row.sealAmount)),
      Number.isFinite(row.coverage) && '全日原因覆盖率 '+boardRate(row.coverage),esc(row.source)].filter(Boolean).join(' · ')+'</small>';
    return;
  }
  host.innerHTML='<details open><summary>近 '+esc(r.lookback)+' 个归档交易日 · '+new Set(history.map(s=>s.symbol)).size+
    ' 只成分股涨停</summary>'+manualReasonNotes(r.conceptNotes?.[row.key])+(history.length?'<ul>'+history.map(stock=>'<li><div><time>'+esc(stock.date)+'</time> '+
      '<button class="tname" type="button" data-stock="'+esc(stock.symbol)+'" data-reason-day="'+esc(stock.date)+'">'+esc(stock.name)+'</button> '+
      '<small>'+esc(rowLevel(stock))+' · '+esc(stock.boardType)+'</small></div>'+evidenceMarkup(stock)+'</li>').join('')+'</ul>':
      '<p class="panel-note">回溯区间内暂无已归档的成分股涨停记录。</p>')+'</details>';
}
const dossierStock=row=>row.symbol
  ? '<button type="button" class="tname" data-stock="'+esc(row.symbol)+'">'+esc(row.name || row.symbol)+'</button>'
  : esc(row.name || '');
const boardRate=rate=>Number.isFinite(rate)?(rate*100).toFixed(1)+'%':'待核';
const boardThemes=row=>[...new Set([...(row.tags || []),...(row.sectors || [])])];
const dossierBoardName=name=>String(name || '').replace(/[^\s·、：:（(][^·、：:（）()]*/g,part=>cleanIndustry(part));
const dossierPreviewCount=6;
const dossierViews={day:null,mode:'',filter:'',report:null};
const boardClock=stamp=>typeof stamp==='string' && /^\d{2}:\d{2}(?::\d{2})?$/.test(stamp)?stamp.slice(0,5):'';
const changeTone=value=>!Number.isFinite(value) || value===0?'':value>0?'up':'down';

function dossierKpis(report) {
  const ladder=report.ladder || {}, coverage=report.coverage || {};
  const tierNames={two:'二板',three:'三板',four:'四板',five_plus:'五板及以上'};
  const tiers=(report.stats?.page_boards || []).filter(b=>b.board_level!=='one' && Number.isFinite(b.promotion_rate));
  const tierDetail=tiers.map(b=>'<span>'+esc(tierNames[b.board_level] || b.board_level)+' <b>'+boardRate(b.promotion_rate)+'</b></span>').join('');
  const promo=tierDetail || (Number.isFinite(ladder.promotionRate)?boardRate(ladder.promotionRate):'<span class="panel-note">晋级率待核</span>');
  const chip=(label,n,unit='',title='')=>'<div class="dossier-kpi"'+(title?' title="'+esc(title)+'"':'')+'><span>'+label+'</span><strong>'+
    (Number.isFinite(n)?esc(n)+(unit?'<small>'+unit+'</small>':''):'<small>待核</small>')+'</strong></div>';
  const levels=(ladder.levels || []).map(v=>v.level+'板 '+v.count+'只').join(' · ');
  return chip('涨停',ladder.total,'只')+chip('最高连板',ladder.highest,'板',levels)+
    '<div class="dossier-kpi" title="'+esc(ladder.source || '')+'"><span>封板率</span><strong>'+boardRate(ladder.sealRate)+'</strong></div>'+
    '<div class="dossier-kpi dossier-promotion"><span>分档晋级率</span><div>'+promo+'</div></div>'+
    chip('炸板未回封',coverage.broken,'只')+chip('盘中回封',coverage.resealed,'只')+chip('跌停撬板',coverage.floors,'只');
}
function dossierStockRow(row) {
  const sequence=[[row.firstSeal,'封'],[row.openTime,'炸'],[row.resealTime,'回']]
    .filter(([stamp])=>boardClock(stamp)).map(([stamp,label])=>'<span><time datetime="'+esc(stamp)+'">'+boardClock(stamp)+'</time> '+label+'</span>');
  const reasons=row.tags || [];
  const tags=reasons.length>1?'<details class="dossier-reasons"><summary class="dossier-tag" title="'+esc(reasons.join('、'))+'">'+
    esc(reasons[0])+' <b>+'+(reasons.length-1)+'</b></summary><small>'+reasons.map(esc).join('、')+'</small></details>':
    reasons.length?'<span class="dossier-tag" title="'+esc(reasons[0])+'">'+esc(reasons[0])+'</span>':'';
  return '<div class="dossier-stock-line"><div class="dossier-stock-id">'+dossierStock(row)+tags+'</div>'+
    '<div class="dossier-quote"><b class="'+changeTone(row.change)+'">'+esc(pct(row.change))+'</b>'+
    (sequence.length?'<small class="dossier-sequence">'+sequence.join(' <i aria-hidden="true">→</i> ')+'</small>':'')+'</div></div>';
}
function dossierFloorStock(row) {
  const figures=[['反弹',row.rebound],['收盘',row.change]].map(([label,n])=>'<span>'+label+' <b class="'+
    changeTone(n)+'">'+esc(pct(n))+'</b></span>').join('');
  const note=[boardClock(row.unsealTime) && '撬板 '+boardClock(row.unsealTime),Number.isFinite(row.unsealAmount) && '成交 '+money(row.unsealAmount)].filter(Boolean);
  const themes=boardThemes(row).map(dossierBoardName);
  const themeNote=themes.length?'<details class="dossier-floor-themes"><summary title="'+esc(themes.join('、'))+'">'+
    esc(themes[0])+(themes.length>1?' +'+(themes.length-1):'')+'</summary><small>'+themes.map(esc).join('、')+'</small></details>':'';
  return '<div class="dossier-floor-head">'+dossierStock(row)+(row.state?'<small>'+esc(row.state)+'</small>':'')+'</div><div class="dossier-floor-moves">'+
    figures+'</div>'+(note.length?'<small class="dossier-floor-note">'+note.map(esc).join(' · ')+'</small>':'')+themeNote;
}
function dossierCard(key,label,rows,line,{unit='只',note='',empty='当前方向暂无记录',fold=false,preview=dossierPreviewCount,headerToggle=false,layout=''}={}) {
  const hiddenRows=fold && rows.length>preview;
  const toggle=hiddenRows?'<button type="button" class="dossier-more" data-board-list="'+key+'" aria-controls="board-list-'+key+
    '" aria-expanded="false" data-show-all="展开全部 '+rows.length+' '+unit+'">展开全部 '+rows.length+' '+unit+'</button>':'';
  return '<section class="dossier-section '+layout+'" data-board-card="'+key+'"><header><h3>'+label+'</h3>'+
    (rows.length?'<small>'+rows.length+' '+unit+'</small>':'')+(note?'<small>'+esc(note)+'</small>':'')+(headerToggle?toggle:'')+'</header>'+
    (rows.length?'<ul id="board-list-'+key+'" class="dossier-list">'+rows.map((r,i)=>'<li'+(hiddenRows && i>=preview?' data-preview-extra hidden':'')+'>'+line(r)+'</li>').join('')+
      '</ul>':'<p class="dossier-empty">'+esc(empty)+'</p>')+
    (headerToggle?'':toggle)+'</section>';
}
function boardTimeline(timeline,report) {
  if (!timeline.length) return '';
  return '<details class="dossier-timeline"><summary>盘面时间轴 <small>'+timeline.length+' 条</small></summary><p class="panel-note">'+
    esc(report.timelineSource)+(report.timelineTruncated?' · 离线节录，原记录 '+esc(report.timelineTotal)+' 条':'')+'</p><ol>'+
    timeline.map(e=>{
      const kind=e.kind || '', tone=e.dimension==='floor'?'floor':kind.includes('回封')?'reseal':e.dimension==='break'?'break':e.dimension;
      const name=e.symbol?dossierStock(e):esc(dossierBoardName(e.name));
      const note=[...boardThemes(e).map(dossierBoardName),e.source].filter(Boolean);
      return '<li><i aria-hidden="true" class="dossier-dot" data-event="'+esc(tone)+'"></i><time>'+esc(e.time)+'</time><div><b>'+
        esc(kind)+'</b> '+name+(note.length?' <small>'+note.map(esc).join(' · ')+'</small>':'')+'</div></li>';
    }).join('')+'</ol></details>';
}
function renderBoardReview(session) {
  const panel=$('board-review'), report=session?.boardReview;
  panel.hidden=!report || Boolean(state.limitLive && reviewing());
  if (panel.hidden) {dossierViews.report=null;return;}
  const theme=$('board-theme'), controls=$('board-dimension');
  if (dossierViews.day!==report.day) {
    dossierViews.day=report.day;
    dossierViews.mode='';
    theme.value='';
  }
  const mode=dossierViews.mode, filter=theme.value;
  if (dossierViews.report===report && dossierViews.filter===filter && dossierViews.renderedMode===mode) return;
  const names=new Set([...(report.timeline || []),...(report.broken || []),...(report.resealed || []),...(report.floors || [])].flatMap(boardThemes));
  for (const row of report.stages || []) {names.add(row.name);boardThemes(row).forEach(n=>names.add(n));}
  for (const row of [...(report.flow?.inflows || []),...(report.flow?.outflows || []),...(session.limitReasons?.groups || [])]) names.add(row.name);
  theme.innerHTML='<option value="">全部方向</option>'+[...names].filter(Boolean).sort((a,b)=>dossierBoardName(a).localeCompare(dossierBoardName(b),'zh'))
    .map(n=>'<option value="'+esc(n)+'">'+esc(dossierBoardName(n))+'</option>').join('');
  theme.value=names.has(filter)?filter:'';
  const chosen=theme.value, matches=row=>!chosen || row.name===chosen || boardThemes(row).includes(chosen);
  Object.assign(dossierViews,{report,filter:chosen,renderedMode:mode});
  controls.querySelectorAll('[data-board-dimension]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.boardDimension===mode)));
  $('board-review-heading').textContent=report.day+' · '+dossierBoardName(report.headline?.basis || '来自本地收盘归档');
  $('board-stage').textContent=report.headline?.label || '待核';
  $('board-stage').dataset.tone=report.headline?.tone || 'neutral';
  $('board-kpis').innerHTML=dossierKpis(report);
  const sections=[], show=key=>!mode || mode===key;
  if (mode==='seal' || (!mode && chosen)) {
    const rows=(session.stocks || []).map(r=>({...r,tags:session.limitReasons?.bySymbol?.[r.symbol]?.tags || [],
      sectors:(r.groups || []).map(g=>g.slice(g.indexOf(':')+1))})).filter(matches);
    sections.push(dossierCard('seal','收盘涨停',rows,dossierStockRow,{fold:true}));
  }
  if (show('break') || show('floor')) {
    const breaks=[];
    for (const [key,label,dimension] of [['resealed','盘中回封','break'],['broken','炸板未回封','break'],['floors','跌停撬板','floor']]) {
      if (!show(dimension)) continue;
      const rows=(report[key] || []).filter(matches), floor=dimension==='floor';
      const empty=chosen?'当前方向暂无记录':report.coverage?.[key]===0?'0 只':'盘中实录待补';
      const card=dossierCard(key,label,rows,floor?dossierFloorStock:dossierStockRow,{fold:!floor,layout:floor?'dossier-floor':'',empty});
      if (floor) sections.push(card);else breaks.push(card);
    }
    if (breaks.length) sections.unshift('<div class="dossier-pair">'+breaks.join('')+'</div>');
  }
  const directions=[];
  const flowDepth=Math.max((report.flow?.inflows || []).filter(matches).length,(report.flow?.outflows || []).filter(matches).length);
  if (show('sector')) directions.push(dossierCard('stage','板块强弱切换',(report.stages || []).filter(matches),
    r=>'<details class="dossier-stage-row"><summary class="dossier-direction" title="'+esc(dossierBoardName(r.name)+' · '+dossierBoardName(r.basis))+'"><b>'+
      esc(dossierBoardName(r.name))+'</b> <span class="signal-badge" data-tone="'+esc(r.tone)+'">'+esc(r.label)+'</span></summary>'+
      '<small>'+esc(dossierBoardName(r.basis))+'</small></details>',{unit:'个',fold:true,headerToggle:true,preview:!mode && flowDepth || dossierPreviewCount}));
  if (show('flow')) {
    const f=report.flow, source=(f?.source==='EASTMONEY'?'东方财富':f?.source) || '';
    for (const [key,label] of [['inflows','行业净流入'],['outflows','行业净流出']]) {
      directions.push(dossierCard(key,label,(f?.[key] || []).filter(matches),r=>
        '<div class="dossier-flow-line"><span>'+esc(dossierBoardName(r.name))+'</span> <b class="'+changeTone(r.net)+'">'+esc(money(r.net))+'</b></div>',
        {unit:'个',note:source,empty:!f || f.missing?'当日行业资金观测暂缺':'当前方向暂无记录'}));
    }
  }
  if(directions.length) sections.push('<div class="dossier-directions" data-mode="'+esc(mode)+'">'+directions.join('')+'</div>');
  const timeline=(report.timeline || []).filter(row=>(!mode || row.dimension===mode) && matches(row));
  $('board-review-body').innerHTML=sections.join('')+boardTimeline(timeline,report);
}
$('board-theme').addEventListener('change',()=>renderBoardReview(selected()));
$('board-dimension').addEventListener('click',event=>{
  const button=event.target.closest('[data-board-dimension]');
  if (button) {dossierViews.mode=button.dataset.boardDimension;renderBoardReview(selected());}
});
$('board-review-body').addEventListener('click',event=>{
  const button=event.target.closest('button[data-board-list]');
  if (!button) return;
  const list=$(button.getAttribute('aria-controls')), open=button.getAttribute('aria-expanded')!=='true';
  list.querySelectorAll('[data-preview-extra]').forEach(row=>{row.hidden=!open;});
  list.dataset.expanded=String(open);
  button.setAttribute('aria-expanded',String(open));
  button.textContent=open?'收起':button.dataset.showAll;
});
