const catalystView = {day:'', timer:null, sequence:0, report:null, adding:new Set(), submitting:false};
const catalystClock = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
const catalystSources = {cninfo:'巨潮资讯',cls:'财联社',overseas:'腾讯外盘',system:'采集任务',auction:'腾讯竞价',hot:'adata · 同花顺热股榜',ifind:'同花顺 iFinD',sasac:'国务院国资委','research-notices':'巨潮原文补核','us-sectors':'美股板块','us-landscape':'美股产业链与宏观','us-ir':'英伟达投资者关系','personal-deepseek':'手动消息 · DeepSeek'};
const catalystPhases = {evening:'21:30 预扫','0850':'08:50 补扫','0905':'09:05 补扫','0915':'09:15 补扫',manual:'手动预扫'};
const catalystStatuses = {ok:'已采集',partial:'部分缺档',error:'暂不可用'};
const rateText = val => Number.isFinite(val) ? (val*100).toFixed(1)+'%' : '—';
const catalystDateTime = stamp => stamp && Number.isFinite(Date.parse(stamp)) ? catalystClock.format(new Date(stamp)) : '—';

function catalystEmpty({lock,collection,scans=[],hidden,autoScan,draftReady,usLandscapeReady}) {
  if (hidden) return '归档候选均已按排除名单隐藏。';
  if (collection?.state === 'closed' || lock?.state === 'closed') return '该日为非交易日。';
  if (lock?.state === 'missed' || lock?.state === 'missing') return '该交易日 09:20 前无有效采集记录，未形成盘前候选。';
  if (collection?.state === 'late') return '该轮采集在 09:20 后完成，未纳入当日候选。';
  if (collection?.state === 'error') return '本轮采集未完成，详情见下方抓取记录。';
  if (collection?.state === 'partial') return '本轮采集有缺口，已核验消息中暂无符合条件的候选。';
  if (lock?.state === 'locked' || collection?.state === 'ok') return '采集已完成，暂无符合条件的催化标的。';
  if (usLandscapeReady && !draftReady) return '隔夜行情已采集，国内催化候选仍待预扫。';
  if (scans.length) return '已有消息采集记录，候选尚未完成核验。';
  return autoScan ? '该交易日尚未采集，自动采集时间见上方。' : '该交易日暂无采集记录，当前服务未启用自动采集。';
}

function catalystScanBusy() {
  return catalystView.submitting || catalystView.report?.scanJob?.state==='running';
}

function paintCatalystScanControls() {
  const busy=catalystScanBusy(), access=catalystView.report?.scanAccess;
  const scan=$('catalyst-scan');
  scan.disabled=busy || access?.allowed===false;
  scan.title=access?.reason || '';
  scan.textContent=busy ? '扫描中…' : '立即扫描';

}

function catalystScanNote(report) {
  if (catalystScanBusy()) return report.ifindConnected ? '正在扫描巨潮公告、财联社加红电报与 iFinD 热点…' : '正在扫描巨潮公告与财联社加红电报…';
  if (report.scanAccess?.allowed===false) return report.scanAccess.reason;
  const job=report.scanJob;
  if (!job) return '';
  if (job.message) return job.message;
  if (job.state==='late') return '本轮超过 09:20 锁池时点，已保留此前有效草稿。';
  return job.state==='ok' || job.state==='partial' ?
    [job.targetDay,job.state==='partial'?'扫描完成（部分数据待补）':'扫描完成',job.count+' 只候选'].join(' · ') : '';
}

function catalystLink(raw) {
  try {
    const url = new URL(raw);
    if (url.protocol === 'https:' && !url.username && !url.password &&
        ['static.cninfo.com.cn','www.cls.cn','m.cls.cn','api3.cls.cn','qt.gtimg.cn'].includes(url.hostname)) return esc(url.href);
  } catch {}
  return '';
}

const decisionLabels = {observe:'✅ 可观察', doubt:'⚠️ 观察但存疑', abandon:'× 放弃'};

function catalystTitle(event) {
  const url = catalystLink(event.url), title = esc(event.title);
  return url ? '<a target="_blank" rel="noopener noreferrer" href="' + url + '">' + title + '</a>' : title;
}

function catalystTime(event) {
  const published = event.precision === 'date' ? event.published + '（仅日期）' : catalystDateTime(event.published);
  return esc([event.publisher || catalystSources[event.source] || '来源待补',
    event.published ? (event.timeLabel||'发布')+' '+published : '发布待核', '首见 ' + catalystDateTime(event.seen)].join(' · '));
}

function researchLink(raw) {
  try {
    const link=new URL(raw);
    return link.protocol==='https:' && !link.username && !link.password ? esc(link.href) : '';
  } catch { return ''; }
}

function researchCard(card) {
  const labels={verified:'已核验',pending:'待落地',risk:'风险或澄清',lead:'待查证',rejected:'未通过核验'};
  const metrics=card.market || {};
  const board=card.board ? [card.board,metrics.median==null?'':'成分中位涨幅 '+pct(metrics.median),
    metrics.ratio==null?'':'涨停占比 '+rateText(metrics.ratio)].filter(Boolean).join(' · ') : '';
  const targets=card.targets.map(row=>{
    const quote=row.quote || {};
    const market=[quote.amount ? '成交 '+money(Number(quote.amount)) : '',quote.turnover ? '换手 '+Number(quote.turnover).toFixed(2)+'%' : '',
      row.quoteDay && quote.amount ? row.quoteDay+' 收盘' : ''].filter(Boolean).join(' · ');
    return '<li><button type="button" class="tname" data-research-stock="'+esc(row.symbol)+'">'+
      esc(row.name)+' <small>'+esc(row.symbol.slice(2))+'</small></button><div class="catalyst-labels"><span class="watch-tag">'+
      esc(row.role)+'</span><strong>'+esc(row.auction?.label || row.state)+'</strong>'+
      (row.inCandidatePool&&!row.shadow&&row.evidenceStatus!=='rejection'?'<span class="watch-tag">其他事件入池</span>':'')+'</div>'+
      '<small>'+esc(row.note === row.state?'':row.note)+'</small>'+(market?'<small>'+esc(market)+'</small>':'')+catalystPlan(row.auctionPlan)+'</li>';
  }).join('');
  const sources=card.evidence.map(item=>{
    const link=researchLink(item.url), title=esc(item.title);
    return '<li>'+(link?'<a href="'+link+'" target="_blank" rel="noopener noreferrer">'+title+'</a>':title)+
      '<small>'+catalystTime(item)+'</small>'+(item.note?'<small>'+esc(item.note)+'</small>':'')+'</li>';
  }).join('');
  return '<article class="catalyst-research-card" data-event-state="'+esc(card.status)+'"><header><span class="watch-tag">'+
    esc(card.kind)+'</span><strong>'+esc(labels[card.status] || '')+'</strong></header><h4>'+esc(card.title)+'</h4>'+
    (board?'<p class="panel-note">'+esc(board)+'</p>':'')+
    (card.relative==null?'':'<p class="panel-note">SMH 较 SPY '+esc(Number(card.relative).toFixed(2))+' 个百分点</p>')+
    (card.stage?'<p class="panel-note">'+esc(card.stage)+'</p>':'')+
    (targets?'<ul class="catalyst-targets">'+targets+'</ul>':'')+'<details><summary>原文与核验依据 · '+card.evidence.length+
    ' 条</summary><ul>'+sources+'</ul></details></article>';
}

function landscapeStats(group) {
  return group.status === 'OK' ? pct(group.change) : '数据不足';
}

function landscapeChains(context) {
  if (!context?.groups?.length) return '';
  const rows=context.groups.map(group=>'<article><header><b>'+esc(group.name)+'</b><strong class="'+
    (group.change>0?'pos':group.change<0?'neg':'')+'">'+landscapeStats(group)+'</strong></header>'+
    '<small>等权涨跌 · '+esc(group.available)+' / '+esc(group.total)+' 只有收盘价</small>'+
    (group.aShareTopics?.length?'<small>A 股映射 · '+group.aShareTopics.map(esc).join('、')+'</small>':'')+'</article>').join('');
  return '<details class="us-landscape"><summary>美股细分产业链 · '+esc(context.groups.length)+' 组 · '+
    esc(context.session)+' 收盘</summary><div class="us-landscape-grid">'+rows+'</div></details>';
}

function landscapeMacro(context) {
  if (!context) return '';
  const lines=Object.values(context.rotation || {}).map(group=>esc(group.name)+' '+landscapeStats(group)+
    '（'+esc(group.available)+'/'+esc(group.total)+'）');
  const macro=(context.macro || []).map(row=>{
    const value=row.status==='OK' ? Number(row.level).toLocaleString('zh-CN',{maximumFractionDigits:2})+esc(row.unit) : '缺数据';
    const change=row.status!=='OK'?'本期暂无同日可比值':row.changeUnit==='bp'
      ? (row.change>0?'+':'')+Number(row.change).toFixed(1)+' bp':pct(row.change);
    return '<article><b>'+esc(row.name)+'</b> '+value+'<small>'+change+
      (row.provider?' · '+esc(row.provider):'')+'</small></article>';
  }).join('');
  const style=context.style==='UNKNOWN'?'待确认（有效 ETF 不足）':esc(context.style);
  return '<div class="us-landscape"><b>隔夜风格 · '+style+'</b><small>'+esc(context.session)+' 美股收盘 · '+
    lines.join(' · ')+'</small><div class="us-landscape-grid">'+macro+'</div></div>';
}

function paintResearch(report) {
  const rejected=new Set((report.rejections || []).filter(row=>row.event.source==='cninfo')
    .map(row=>JSON.stringify([row.symbol,row.event.title])));
  const digest=/(?:^|财联社)\s*(?:\d{1,2}月\d{1,2}日)?(?:早间|午间|晚间)?新闻精选(?=$|[】｜|：:（(])/;
  const cards=(report.research || []).flatMap(card=>{
    if (card.status==='risk') return [card];
    if (digest.test(card.title)) return [];
    const targets=card.targets.filter(row=>!((row.evidenceStatus==='rejection'||card.status==='rejected') &&
      rejected.has(JSON.stringify([row.symbol,card.title]))));
    return targets.length || !card.targets.length ? [{...card,targets}] : [];
  });
  const sectors=report.usSectors || [];
  const groups=[
    ['catalyst-research','板块与重点事件卡片',cards.filter(row=>row.status!=='risk' &&
      (row.status!=='rejected'||row.targets.some(target=>target.shadow))), '暂无通过映射或等待原文核验的重点事件。'],
    ['catalyst-risks','盘前风险与澄清避雷',cards.filter(row=>row.status==='risk'),'本轮暂无已归档的风险与澄清。']
  ];
  for (const [id,title,rows,empty] of groups) {
    const compact=id==='catalyst-research' ? rows.slice(0,6) : rows;
    const more=rows.slice(compact.length);
    const markup='<h3>'+title+'</h3>'+(rows.length
      ? '<div class="catalyst-research-grid">'+compact.map(researchCard).join('')+'</div>'
      : '<p class="panel-note catalyst-research-empty">'+empty+'</p>')+
      (more.length?'<details class="catalyst-audit"><summary>更多事件与待核线索 · '+more.length+
        '</summary><div class="catalyst-research-grid">'+more.map(researchCard).join('')+'</div></details>':'');
    const panel=$(id);
    if (panel.dataset.markup!==markup) {
      panel.innerHTML=markup;
      panel.dataset.markup=markup;
    }
  }
  const overseas=$('catalyst-us-sectors');
  const freshSectors=sectors.some(row=>!row.stale), chains=landscapeChains(report.usLandscape);
  overseas.hidden=!freshSectors && !chains;
  const markup=(freshSectors?sectors:[]).map(row=>'<span><b>'+esc(row.title)+'</b> '+pct(row.change)+
    '<small>'+esc(row.session+' 美股收盘 · 较 SPY '+Number(row.relative).toFixed(2)+' 个百分点'+
      (row.provider?' · '+row.provider+(row.benchmarkProvider!==row.provider?'/'+row.benchmarkProvider:''):'')+
      (row.stale?' · 旧行情':'')+(row.verified?' · 公司事件已核验':''))+'</small></span>').join('')+chains;
  if (overseas.dataset.markup!==markup) {
    const expanded=overseas.querySelector?.('details')?.open;
    overseas.innerHTML=markup;
    if (expanded && overseas.querySelector('details')) overseas.querySelector('details').open=true;
    overseas.dataset.markup=markup;
  }
}

function paintIfind(report) {
  const result=report.ifind;
  const used=new Set((report.research || []).flatMap(card=>card.evidence
    .filter(event=>event.source==='ifind').map(event=>event.title)));
  const all=result?.rows || [], rows=all.filter(row=>!used.has(row.title));
  paintIfindAccess(report.ifindAccess);
  $('ifind-label').textContent=all.length ? '· '+rows.length+' 条原始线索'+(used.size?' · '+used.size+' 条并入证据链':'') : '';
  $('ifind-status').textContent=result?.errors?.join(' · ') || (rows.length ? '' :
    all.length ? '本轮线索已并入事件证据链' : result ? '本轮暂无热点线索' : report.ifindConnected ? '该交易日尚无 iFinD 采集记录' : '');
  $('ifind-rows').innerHTML=rows.map(row=>{
    let url;
    try {
      const link=new URL(row.url);
      if (link.protocol==='https:' && !link.username && !link.password) url=esc(link.href);
    } catch {}
    const title=esc(row.title);
    return '<li>'+(url?'<a href="'+url+'" target="_blank" rel="noopener noreferrer">'+title+'</a>':title)+
      '<br><small>'+catalystTime({...row,publisher:row.source,source:'ifind'})+'</small></li>';
  }).join('');
}

function catalystEvidence(event, scoped=true) {
  const association = !scoped ? '' : event.direct?'直接关联':'板块核心映射';
  const note = esc([association,event.proof.note].filter(Boolean).join(' · '));
  const time = catalystTime(event);
  return '<div class="catalyst-evidence"><div class="catalyst-evidence-heading"><span class="watch-tag">' + esc(event.proof.kind) +
    '</span> ' + catalystTitle(event) + '</div><small title="'+note+'">' + note + '</small><small title="'+time+'">' + time + '</small></div>';
}

function catalystValidation(row) {
  const hot = row.popularity;
  const popularity = hot ? hot.rank != null ? '第 '+hot.rank+' 名' : '本次未上榜' : '热榜暂缺';
  const limits = row.limitUps60 != null ? row.limitUps60 + ' 次' : '待补';
  const bigDays = row.bigDays60==null ? '' : ' · ≥10% 大阳 '+row.bigDays60+' 次';
  const samples = row.limitSamples ? ' · 核验 '+row.limitSamples+'/60 日' : '';
  const hotSource = hot ? hot.name+' · 采集 '+catalystDateTime(hot.stamp) : '';
  return '<div class="catalyst-validation"><div title="近 20 日成交额中位数">20 日中位 <b>' + money(row.typical) +
    '</b></div><small title="'+esc('近 60 日收盘涨停 '+limits+bigDays+samples)+'">60 日涨停 ' + esc(limits+bigDays+samples) +
    '</small><div><b>近 5 日</b> ' + pct(row.runup) +
    (row.runupRisk ? ' <small class="catalyst-status catalyst-position-risk" data-tone="risk">潜伏盘兑现风险</small>' : '') +
    '</div><div' + (hotSource ? ' title="'+esc(hotSource)+'"' : '') + '><b>热门度</b> ' + esc(popularity) +
    (hot ? ' <small>'+esc(hot.name)+'</small>' : '') + '</div></div>';
}

function catalystPlan(plan, compact=false) {
  if (!plan) return '';
  const entry = '高开 '+plan.gapMin+'%–'+plan.gapMax+'% · 竞价额 ≥ '+money(plan.effectiveCash);
  const follow = '平／低开无量放弃 · 一字封死看风向';
  return '<small class="catalyst-plan"'+(compact?' title="'+esc(follow)+'"':'')+'>'+entry+
    (compact?'':'保留 · '+follow)+'</small>';
}

function catalystWatch(row, enabled) {
  if (row.inWatch) return '<span class="watch-tag">已入池</span>';
  if (row.risk || row.auction?.status==='risk') return '<small>风险股</small>';
  if (!enabled) return '<small>—</small>';
  const pending = catalystView.adding.has(row.symbol);
  const primary = row.decision?.state !== 'abandon' && row.auction?.status !== 'rejected';
  return '<button type="button" class="reset'+(primary?' action-primary':'')+'" data-catalyst-add="'+esc(row.symbol)+'"'+
    (pending?' disabled':'')+'>'+(pending?'加入中…':'加入盯盘')+'</button>';
}

function catalystRow(row, watchEnabled=false, missedAuction=false) {
  const a = row.auction || {};
  const state = row.decision || {state:'doubt',reason:'等待竞价核验'};
  const type = row.risk ? 'risk' : a.status || 'watch';
  const prefix = a.price > 0 ? ' · ' + price(a.price) : '';
  const close = row.dayClose && a.price ? pct((row.dayClose/a.price-1)*100) : '—';
  const high = row.nextHigh && a.price ? pct((row.nextHigh/a.price-1)*100) : '—';
  const label = row.risk ? '正式风险公告 · 取消关注' : a.label || (row.preview ? '预扫候选' : missedAuction ? '竞价未实时采样' : '待竞价核验');
  const covered = row.covered ? '技术 + 催化' : row.role;
  return '<tr><td data-label="核心标的 / 判断"><button type="button" class="tname" data-catalyst-detail="'+esc(row.symbol)+'">' +
    esc(row.name) + '</button><small class="catalyst-stock-code">' + esc(row.symbol.slice(2)) +
    '</small><div class="catalyst-labels"><span class="watch-tag">' + esc(covered) + '</span>' +
    (row.core ? '<span class="watch-tag">' + esc(row.core) + '</span>' : '') +
    (row.resonance?.length ? '<span class="watch-tag" title="'+esc(row.resonance.join('、'))+'">主线共振</span>' : '') +
    '<b data-decision="' + esc(state.state) + '">' + esc(decisionLabels[state.state]) + '</b>' +
    (state.mode ? '<span class="watch-tag">'+esc(state.mode)+'</span>' : '') +
    '</div><small class="catalyst-reason" title="'+esc(state.reason)+'">' + esc(state.reason) + '</small></td><td data-label="催化与依据">' + row.events.map(event=>catalystEvidence(event)).join('') +
    (row.risk ? '<small>' + catalystTitle(row.risk) + '</small><small>' + catalystTime(row.risk) + '</small>' : '') +
    '</td><td data-label="三维验证">'+catalystValidation(row)+'</td><td data-label="09:25 竞价跟踪">' + catalystPlan(row.auctionPlan,true) +
    '<strong class="catalyst-status" data-tone="' + esc(type) + '">' + esc(label) + '</strong>' +
    (a.stamp ? '<small>' + esc(['腾讯竞价 '+a.stamp.replace(/^(..)(..)(..)$/, '$1:$2:$3'),
    a.gap == null?'':pct(a.gap)+prefix,a.amount == null?'':money(a.amount),a.ratio == null?'':rateText(a.ratio)].filter(Boolean).join(' · ')) + '</small>' : '') +
    '</td><td data-label="收盘 / 次日溢价"><strong>' + close + ' / ' + high + '</strong>' +
    (row.settlementNote ? '<small>' + esc(row.settlementNote) + '</small>' : '') + '</td><td data-label="盯盘">'+
    catalystWatch(row,watchEnabled)+'</td></tr>';
}

function paintCatalyst(report) {
  const {day,dates,rows,themes=[],rejections=[],scans,overseas,lock,metrics:m} = report;
  catalystView.report = report;
  const statuses = {locked:lock?.recovered?'已补锁 09:20 前候选':'已按 09:20 锁池',
    missing:'09:20 前没有完成候选采集',missed:'错过当日锁池窗口'};
  const missedAuction = report.auctionState==='missed';
  const notes = [day, lock ? statuses[lock.state] : '预扫 · 09:20 锁池', '影子验证'];
  if (report.usLandscapeReady && !report.draftReady && !lock) notes.push('国内催化候选仍待预扫');
  if (missedAuction) notes.push('竞价未实时采样');
  if (lock?.draftState === 'partial') notes.push('采集有缺档');
  if (report.hidden) notes.push(report.hidden+' 只归档标的因当前排除名单隐藏');
  if (report.pendingPdf) notes.push(report.pendingPdf+' 份公告待核原件');
  if (report.collection) notes.push('最近一轮 '+catalystDateTime(report.collection.stamp));
  const next=report.nextScan;
  if (next) notes.push('下次计划 '+catalystDateTime(next.at)+' '+(next.phase==='evening'?'预扫':'补扫')+
    (next.day && next.day!==day ? '（'+next.day+' 交易日）' : ''));
  const scanNote=catalystScanNote(report);
  if (scanNote) notes.push(scanNote);
  const status = $('catalyst-status');
  status.title = status.textContent = notes.join(' · ');
  $('catalyst-pool-title').textContent=lock?'核心催化候选池':'明日核心催化候选池';
  paintCatalystScanControls();
  paintResearch(report);
  paintIfind(report);
  const selection = [...new Set([day,report.upcomingDay,...dates].filter(Boolean))].sort().reverse();
  const select = $('catalyst-day');
  const signature = selection.join(',');
  if (select.dataset.dates !== signature) {
    select.innerHTML = selection.map(id=>'<option value="'+esc(id)+'">'+esc(id)+'</option>').join('');
    select.dataset.dates = signature;
  }
  select.value = day;
  $('catalyst-metrics').setAttribute('data-empty',String(!m.quoted && !m.closeN && !m.nextN));
  $('catalyst-metrics').innerHTML = !m.quoted && !m.closeN && !m.nextN
    ? '<p class="panel-note">'+(m.count?m.count+' 只已锁定，暂无实测竞价或溢价样本。':'暂无实测竞价或溢价样本，09:25 采样后更新。')+'</p>'
    : kpi('新增覆盖',lock?.state==='locked' && m.new != null ? m.new+' 只' : '—',
        lock?.state==='locked'?('催化 '+m.count+' 只'):lock?'本日未形成样本':'待锁池') +
    kpi('竞价通过率',rateText(m.passRate),m.passed+' / '+m.quoted+' · 一字 '+m.sealed+' · 待核 '+(m.missing+m.atLimit)+(m.risk?' · 风险 '+m.risk:'')) +
    kpi('当日收盘溢价',pct(m.close),'有效样本 '+m.closeN) +
    kpi('次日冲高溢价',pct(m.nextHigh),'有效样本 '+m.nextN) +
    kpi('高开低走率',rateText(m.fadeRate),m.fadeN+' / '+m.closeN+' · 高开 ≥2%，较竞价跌 ≥3%');
  const focus=$('catalyst-themes');
  focus.hidden=!themes.length || Boolean(report.research?.length);
  focus.innerHTML=themes.map(theme=>'<article><h3>'+esc(theme.name)+'</h3><small>核验 '+theme.coreCount+
    ' 只核心标的</small>'+catalystEvidence(theme.event,false)+'</article>').join('');
  $('catalyst-rejections').hidden=!rejections.length;
  $('catalyst-rejected-rows').innerHTML=rejections.map(item=>'<li><b data-decision="abandon">× 放弃</b> '+
    esc(item.name+' '+item.symbol.slice(2)+' · '+item.reason)+' · '+catalystTitle(item.event)+'<br><small>'+
    catalystTime(item.event)+'</small></li>').join('');
  const macro = $('catalyst-overseas');
  macro.innerHTML = overseas.map(item=>'<span><b>'+esc(item.name)+'</b> '+pct(item.change)+
    '<small>'+esc([catalystDateTime(item.stamp),item.mode || (item.delayed?'延时快照':''),item.stale?'旧行情':''].filter(Boolean).join(' · '))+'</small></span>').join('') || (report.usSectors?.some(row=>!row.stale)?'':'<p class="panel-note">暂无可用外盘快照。</p>');
  macro.innerHTML += landscapeMacro(report.usLandscape);
  const tableRows = rows.map(row=>catalystRow(row,report.watchEnabled,missedAuction)).join('') ||
    '<tr><td class="empty" colspan="6">'+catalystEmpty(report)+'</td></tr>';
  const table = $('catalyst-rows');
  if (table.dataset.markup !== tableRows) {
    table.innerHTML = tableRows;
    table.dataset.markup = tableRows;
  }
  const audit = scans.map(scan=>'<li>'+esc([catalystPhases[scan.phase] || (scan.phase==='auction'?'09:25 验真':'盘中风险检查'),catalystSources[scan.source],
    catalystStatuses[scan.state],catalystDateTime(scan.stamp),(scan.added==null ? scan.count+' 条' : '本轮新增 '+scan.added+' 条（窗口累计 '+scan.cumulative+' 条）'),...(scan.errors || [])].filter(Boolean).join(' · '))+'</li>');
  $('catalyst-scans').innerHTML = audit.join('') || '<li>暂无采集记录</li>';
}

async function loadCatalyst(manual=false) {
  if (!served || wb.page !== 'catalyst') return;
  const feedback=$('catalyst-update-status'), button=$('catalyst-reload');
  if (manual && button.disabled) return;
  clearTimeout(catalystView.timer);
  const sequence=++catalystView.sequence;
  button.disabled=manual;
  if (manual) {
    feedback.hidden=false;
    feedback.textContent='正在读取本地归档…';
  }
  $('catalyst-offline').hidden=true;
  $('catalyst-body').hidden=false;
  $('catalyst-scan').hidden=false;
  try {
    const payload = await workbenchRequest('/catalyst'+(catalystView.day?'?day='+encodeURIComponent(catalystView.day):''));
    if (sequence===catalystView.sequence && wb.page==='catalyst') {
      paintCatalyst(payload);
      if (manual) feedback.textContent='已读取本地归档 · '+catalystDateTime(new Date().toISOString());
    }
  } catch (error) {
    if (sequence===catalystView.sequence) {
      (manual?feedback:$('catalyst-status')).textContent=error.message || '暂时无法读取影子池';
    }
  } finally {
    if (sequence===catalystView.sequence) {
      button.disabled=false;
      if (wb.page==='catalyst' && !catalystView.submitting) {
        catalystView.timer=setTimeout(loadCatalyst,catalystScanBusy() ? 1500 : 20000);
      }
    }
  }
}

async function startCatalystScan() {
  if (!served || wb.page!=='catalyst' || catalystScanBusy() || catalystView.report?.scanAccess?.allowed===false) return;
  catalystView.submitting=true;
  clearTimeout(catalystView.timer);
  ++catalystView.sequence;
  $('catalyst-reload').disabled=false;
  const feedback=$('catalyst-update-status');
  feedback.hidden=true;
  $('catalyst-status').textContent='正在扫描巨潮公告与财联社加红电报…';
  paintCatalystScanControls();
  try {
    const job=await workbenchRequest('/catalyst-scan',{});
    catalystView.report={...catalystView.report,scanJob:job};
    catalystView.day='';
  } catch (error) {
    feedback.textContent=error.message || '扫描暂时无法启动';
    feedback.hidden=false;
  } finally {
    catalystView.submitting=false;
    paintCatalystScanControls();
    await loadCatalyst();
  }
}

$('catalyst-scan').addEventListener('click',startCatalystScan);
$('catalyst-reload').addEventListener('click',()=>loadCatalyst(true));
let ifindLinkOpened=false;
function paintIfindAccess(access) {
  $('ifind-form').hidden=!served || !access;
  if (!access) return;
  $('ifind-access').textContent=access.message+(access.remembered?' · 已保存到本机钥匙串':'');
  $('ifind-token').required=!access.configured;
  $('ifind-token').placeholder=access.configured?'留空使用当前密钥':'粘贴官方 MCP 密钥';
  $('ifind-remember-label').hidden=!access.canRemember;
  $('ifind-remember').disabled=!access.canRemember;
  $('ifind-forget').hidden=!access.configured && !access.remembered;
  const alert=$('ifind-alert');
  const message=$('ifind-alert-message');
  if (message.textContent!==access.message) message.textContent=access.message;
  alert.hidden=!access.notice;
  if (served && !ifindLinkOpened && location.hash==='#catalyst' && new URLSearchParams(location.search).get('connect')==='ifind') {
    ifindLinkOpened=true;
    openIfindPanel();
  }
}

function openIfindPanel() {
  const panel=$('catalyst-ifind');
  panel.parentElement.open=true;
  panel.open=true;
  requestAnimationFrame(()=>{ panel.scrollIntoView({block:'center'}); $('ifind-token').focus({preventScroll:true}); });
}
$('ifind-manage').addEventListener('click',openIfindPanel);

async function manageIfind(forget) {
  const input=$('ifind-token'), feedback=$('ifind-feedback'), button=$('ifind-connect');
  if (button.disabled || !served || $('ifind-form').hidden) return;
  button.disabled=$('ifind-forget').disabled=true;
  feedback.textContent=forget?'正在移除本机授权…':'正在向 iFinD 验证热点资讯权限…';
  try {
    const remember=$('ifind-remember');
    const result=await workbenchRequest(forget?'/ifind-forget':'/ifind-session',
      forget?{}:{token:input.value.trim() || null,remember:remember.checked && !remember.disabled},45000);
    input.value='';
    feedback.textContent=result.message;
  } catch (error) { feedback.textContent=error.message || '连接失败，请稍后重试。'; }
  finally {
    button.disabled=$('ifind-forget').disabled=false;
    await loadCatalyst(true);
  }
}

$('ifind-form').addEventListener('submit',event=>{
  event.preventDefault();
  return manageIfind(false);
});
$('ifind-forget').addEventListener('click',()=>manageIfind(true));
$('catalyst-day').addEventListener('change',event=>{
  catalystView.day=event.target.value;
  $('catalyst-update-status').hidden=true;
  loadCatalyst();
});

async function addCatalystWatch(row, day) {
  if (catalystView.adding.has(row.symbol)) return;
  const status = $('catalyst-watch-status');
  status.hidden=false;
  status.textContent='正在加入 '+row.name+'…';
  catalystView.adding.add(row.symbol);
  paintCatalyst(catalystView.report);
  try {
    const updated = await workbenchRequest('/watch-adjustment', {
      day,code:row.symbol.slice(2),action:'add',source:'catalyst'
    });
    const archive = data.find(session=>session.observation?.targetDate===day);
    if (archive) archive.observation=updated;
    status.textContent=row.name+' 已加入当日观察池';
    await loadCatalyst();
  } catch (error) { status.textContent=error.message; }
  finally {
    catalystView.adding.delete(row.symbol);
    if (wb.page==='catalyst' && catalystView.report) paintCatalyst(catalystView.report);
  }
}

$('catalyst-rows').addEventListener('click', event => {
  const button=event.target.closest('[data-catalyst-detail], [data-catalyst-add]');
  const report=catalystView.report;
  const row=report?.rows.find(item=>item.symbol===(button?.dataset.catalystDetail || button?.dataset.catalystAdd));
  if (!row) return;
  if (button.dataset.catalystAdd) {
    addCatalystWatch(row,report.day);
    return;
  }
  openCatalystStock(row,report.day);
});

function openCatalystResearch(event) {
  const button=event.target.closest('[data-research-stock]');
  const report=catalystView.report;
  const row=report?.research?.flatMap(card=>card.targets).find(item=>item.symbol===button?.dataset.researchStock);
  if (row) openCatalystStock(row,report.day);
}

for (const id of ['catalyst-research','catalyst-risks']) $(id).addEventListener('click',openCatalystResearch);

function openCatalystStock(row, day) {
  const archive=data.find(session=>session.date<=(row.quoteDay || day));
  const saved={...row.quote,
    ...archive?.capacity?.find(stock=>stock.symbol===row.symbol),
    ...archive?.seatBoard?.find(stock=>stock.symbol===row.symbol),
    ...archive?.stocks?.find(stock=>stock.symbol===row.symbol)};
  const auction=row.auction || {};
  const stock={...saved,symbol:row.symbol,name:row.name,code:row.symbol.slice(2),market:row.market || saved.market,
    snapshotDay:archive?.date,
    groups:saved.groups || [],medianAmount20:row.typical,close:saved.close ?? auction.price ?? row.quote?.close,
    change:saved.change ?? auction.gap};
  openStockDetail(stock,{...archive?.details?.[row.symbol],intradayDay:archive?.date},day,'notices','day','catalyst');
}
