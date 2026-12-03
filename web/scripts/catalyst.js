const catalystView = {day:'', timer:null, sequence:0, report:null, adding:new Set()};
const catalystClock = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
const catalystSources = {cninfo:'巨潮资讯',cls:'财联社',overseas:'腾讯外盘',system:'采集任务',auction:'腾讯竞价',hot:'adata · 同花顺热股榜'};
const catalystPhases = {evening:'21:30 预扫','0850':'08:50 补扫','0905':'09:05 补扫','0915':'09:15 补扫'};
const catalystStatuses = {ok:'已采集',partial:'部分缺档',error:'暂不可用'};
const rateText = val => Number.isFinite(val) ? (val*100).toFixed(1)+'%' : '—';
const catalystDateTime = stamp => stamp && Number.isFinite(Date.parse(stamp)) ? catalystClock.format(new Date(stamp)) : '—';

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
  return esc([catalystSources[event.source] || '来源待补', '发布 ' + published, '首见 ' + catalystDateTime(event.seen)].join(' · '));
}

function catalystEvidence(event, scoped=true) {
  const association = !scoped ? '' : event.direct?'直接关联':'板块核心映射';
  return '<div class="catalyst-evidence"><span class="watch-tag">' + esc(event.proof.kind) + '</span> ' + catalystTitle(event) +
    '<small>' + esc([association,event.proof.note].filter(Boolean).join(' · ')) + '</small><small>' + catalystTime(event) + '</small></div>';
}

function catalystValidation(row) {
  const hot = row.popularity;
  const popularity = hot ? hot.rank != null ? '第 '+hot.rank+' 名' : '本次未上榜' : '热榜暂缺';
  const limits = row.limitUps60 != null ? row.limitUps60 + ' 次' : '待补';
  const samples = row.limitSamples ? ' · 核验 '+row.limitSamples+'/60 日' : '';
  return '<div class="catalyst-validation"><div><b>股性与容量</b><small>20 日成交额中位数 ' + money(row.typical) +
    '</small><small>近 60 日收盘涨停 ' + esc(limits+samples) + '</small></div><div><b>位置</b> ' + pct(row.runup) +
    (row.runupRisk ? '<small class="catalyst-status" data-tone="risk">潜伏盘兑现风险</small>' : '') +
    '</div><div><b>热门度</b> ' + esc(popularity) +
    (hot ? '<small>'+esc(hot.name+' · 采集 '+catalystDateTime(hot.stamp))+'</small>' : '') + '</div></div>';
}

function catalystPlan(plan) {
  if (!plan) return '';
  return '<small class="catalyst-plan">高开 '+plan.gapMin+'%–'+plan.gapMax+'%且竞价额 ≥ '+money(plan.effectiveCash)+
    '保留 · 平／低开无量放弃 · 一字封死看风向</small>';
}

function catalystWatch(row, enabled) {
  if (row.inWatch) return '<span class="watch-tag">已入池</span>';
  if (row.risk || row.auction?.status==='risk') return '<small>风险股</small>';
  if (!enabled) return '<small>—</small>';
  const pending = catalystView.adding.has(row.symbol);
  return '<button type="button" class="reset" data-catalyst-add="'+esc(row.symbol)+'"'+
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
  return '<tr><td><button type="button" class="tname" data-catalyst-detail="'+esc(row.symbol)+'">' +
    esc(row.name) + '</button><small>' + esc(row.symbol.slice(2)) +
    '</small><div class="catalyst-labels"><span class="watch-tag">' + esc(covered) + '</span>' +
    (row.core ? '<span class="watch-tag">' + esc(row.core) + '</span>' : '') +
    '<b data-decision="' + esc(state.state) + '">' + esc(decisionLabels[state.state]) + '</b>' +
    (state.mode ? '<span class="watch-tag">'+esc(state.mode)+'</span>' : '') +
    '</div><small>' + esc(state.reason) + '</small></td><td>' + row.events.map(event=>catalystEvidence(event)).join('') +
    (row.risk ? '<small>' + catalystTitle(row.risk) + '</small><small>' + catalystTime(row.risk) + '</small>' : '') +
    '</td><td>'+catalystValidation(row)+'</td><td>' + catalystPlan(row.auctionPlan) +
    '<strong class="catalyst-status" data-tone="' + esc(type) + '">' + esc(label) + '</strong>' +
    (a.stamp ? '<small>' + esc(['腾讯竞价 '+a.stamp.replace(/^(..)(..)(..)$/, '$1:$2:$3'),
    a.gap == null?'':pct(a.gap)+prefix,a.amount == null?'':money(a.amount),a.ratio == null?'':rateText(a.ratio)].filter(Boolean).join(' · ')) + '</small>' : '') +
    '</td><td><strong>' + close + ' / ' + high + '</strong>' +
    (row.settlementNote ? '<small>' + esc(row.settlementNote) + '</small>' : '') + '</td><td>'+
    catalystWatch(row,watchEnabled)+'</td></tr>';
}

function paintCatalyst(report) {
  const {day,dates,rows,themes=[],rejections=[],scans,overseas,lock,metrics:m} = report;
  catalystView.report = report;
  const statuses = {locked:lock?.recovered?'已补锁 09:20 前候选':'已按 09:20 锁池',
    missing:'09:20 前没有完成候选采集',missed:'错过当日锁池窗口'};
  const missedAuction = report.auctionState==='missed';
  const notes = [day, lock ? statuses[lock.state] : '预扫 · 09:20 锁池', '影子验证'];
  if (missedAuction) notes.push('竞价未实时采样');
  if (lock?.draftState === 'partial') notes.push('采集有缺档');
  if (report.hidden) notes.push(report.hidden+' 只归档标的因当前排除名单隐藏');
  if (report.pendingPdf) notes.push(report.pendingPdf+' 份公告待核原件');
  $('catalyst-status').textContent = notes.join(' · ');
  const selection = [day,...dates.filter(item=>item!==day)].sort().reverse();
  const select = $('catalyst-day');
  const signature = selection.join(',');
  if (select.dataset.dates !== signature) {
    select.innerHTML = selection.map(id=>'<option value="'+esc(id)+'">'+esc(id)+'</option>').join('');
    select.dataset.dates = signature;
  }
  select.value = day;
  $('catalyst-metrics').innerHTML =
    kpi('新增覆盖',lock?.state==='locked' && m.new != null ? m.new+' 只' : '—',
        lock?.state==='locked'?('催化 '+m.count+' 只'):lock?'本日未形成样本':'待锁池') +
    kpi('竞价通过率',rateText(m.passRate),m.passed+' / '+m.quoted+' · 一字 '+m.sealed+' · 待核 '+(m.missing+m.atLimit)+(m.risk?' · 风险 '+m.risk:'')) +
    kpi('当日收盘溢价',pct(m.close),'有效样本 '+m.closeN) +
    kpi('次日冲高溢价',pct(m.nextHigh),'有效样本 '+m.nextN) +
    kpi('高开低走率',rateText(m.fadeRate),m.fadeN+' / '+m.closeN+' · 高开 ≥2%，较竞价跌 ≥3%');
  const focus=$('catalyst-themes');
  focus.hidden=!themes.length;
  focus.innerHTML=themes.map(theme=>'<article><h3>'+esc(theme.name)+'</h3><small>核验 '+theme.coreCount+
    ' 只核心标的</small>'+catalystEvidence(theme.event,false)+'</article>').join('');
  $('catalyst-rejections').hidden=!rejections.length;
  $('catalyst-rejected-rows').innerHTML=rejections.map(item=>'<li><b data-decision="abandon">× 放弃</b> '+
    esc(item.name+' '+item.symbol.slice(2)+' · '+item.reason)+' · '+catalystTitle(item.event)+'<br><small>'+
    catalystTime(item.event)+'</small></li>').join('');
  const macro = $('catalyst-overseas');
  macro.hidden = !overseas.length;
  macro.innerHTML = overseas.map(item=>'<span><b>'+esc(item.name)+'</b> '+pct(item.change)+
    '<small>'+esc([catalystDateTime(item.stamp),item.delayed?'延时':'',item.stale?'旧行情':''].filter(Boolean).join(' · '))+'</small></span>').join('');
  const tableRows = rows.map(row=>catalystRow(row,report.watchEnabled,missedAuction)).join('') ||
    '<tr><td class="empty" colspan="6">'+(lock?.state==='locked'?'本日无合格催化标的。':'暂无该交易日候选记录。')+'</td></tr>';
  const table = $('catalyst-rows');
  if (table.dataset.markup !== tableRows) {
    table.innerHTML = tableRows;
    table.dataset.markup = tableRows;
  }
  const audit = scans.map(scan=>'<li>'+esc([catalystPhases[scan.phase] || (scan.phase==='auction'?'09:25 验真':'盘中风险检查'),catalystSources[scan.source],
    catalystStatuses[scan.state],catalystDateTime(scan.stamp),scan.count+' 条',...(scan.errors || [])].filter(Boolean).join(' · '))+'</li>');
  $('catalyst-scans').innerHTML = audit.join('') || '<li>暂无采集记录</li>';
}

async function loadCatalyst() {
  if (!served || wb.page !== 'catalyst') return;
  clearTimeout(catalystView.timer);
  const sequence=++catalystView.sequence;
  $('catalyst-offline').hidden=true;
  $('catalyst-body').hidden=false;
  try {
    const payload = await workbenchRequest('/catalyst'+(catalystView.day?'?day='+encodeURIComponent(catalystView.day):''));
    if (sequence===catalystView.sequence && wb.page==='catalyst') paintCatalyst(payload);
  } catch (error) {
    if (sequence===catalystView.sequence) $('catalyst-status').textContent=error.message || '暂时无法读取影子池';
  } finally {
    if (sequence===catalystView.sequence && wb.page==='catalyst') catalystView.timer=setTimeout(loadCatalyst,20000);
  }
}

$('catalyst-reload').addEventListener('click',loadCatalyst);
$('catalyst-day').addEventListener('change',event=>{catalystView.day=event.target.value;loadCatalyst();});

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
  const archive=data.find(session=>session.date===report.day);
  const saved=archive?.stocks?.find(stock=>stock.symbol===row.symbol) || {};
  const auction=row.auction || {};
  const stock={...saved,symbol:row.symbol,name:row.name,code:row.symbol.slice(2),market:row.market,
    groups:saved.groups || [],medianAmount20:row.typical,close:saved.close ?? auction.price,change:saved.change ?? auction.gap};
  openStockDetail(stock,archive?.details?.[row.symbol] || {},report.day,'notices','day','catalyst');
});
