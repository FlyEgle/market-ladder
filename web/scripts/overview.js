function kpi(label, metric, comment, {tone='',warning=''}={}) {
  const badge = warning ? ' <span class="limit-warning">'+esc(warning)+'</span>' : '';
  return '<article class="kpi"><h2>' + esc(label) + badge + '</h2><strong'+
    (tone ? ' class="'+esc(tone)+'"' : '')+'>' + esc(metric) + '</strong><small>' + esc(comment) + '</small></article>';
}

function overview(session) {
  if (state.limitLive && reviewing()) return renderLimitMetrics(session);
  const stocks = session?.stocks || [], groups = session?.groups || [];
  const height = Math.max(0, ...stocks.map(row => row.streak));
  const top = stocks.filter(row => row.streak === height);
  const byBoard = (kind) => groups.filter(row => row.kind === kind).length;
  const conceptMissing = !session || session.issues.some(item => item.label.includes('通达信'));
  const limit = stocks.length ? String(stocks.length) : session && !session.issues.length ? '0' : '—';
  $('kpis').innerHTML =
    kpi('确认涨停', limit, '只 · 个股去重') +
    kpi('最高连板', height ? height + (top.some(row => row.streakLowerBound) ? '+ 板' : ' 板') : '—', top.map(row => row.name).join('、') || '暂无已核验个股') +
    kpi('涨停行业', value(byBoard('industry')), '个 · 有涨停成分') +
    kpi('涨停概念', conceptMissing ? '—' : value(byBoard('concept')), conceptMissing ? '等待通达信成分映射' : '个 · 有涨停成分');
  const issues = session?.issues || [{ label:'等待首次收盘归档', count:null }];
  const extra = session ? '报价 ' + value(session.coverage.quotes) + ' / ' + value(session.coverage.expected) +
    (session.schemaVersion >= 3 ? ' · 确认扫雷排除 ' + value(session.coverage.riskExcluded) + ' 只涨停股' : '') : '';
  const excluded = session?.coverage.exclusionListSize || 0;
  $('excluded-stocks').hidden = !excluded;
  $('excluded-stocks').textContent = '排除名单 ' + value(excluded) + ' 只';
  const excludedDetails = excluded ? '<li>已对归档应用自定义排除名单，移除 ' + value(session.coverage.excludedArchivedHits) + ' 只归档涨停股。' +
    (typeof session.coverage.universeExcluded === 'number' ? '本日采集前已排除 ' + value(session.coverage.universeExcluded) + ' 只范围内股票。' : '') + '</li>' : '';
  const quality = $('quality');
  quality.classList.toggle('partial', issues.length > 0);
  quality.innerHTML = '<summary><i class="dot" aria-hidden="true"></i><strong>' +
    (issues.length ? '覆盖待核验' : '收盘已核验') + '</strong><span>' + esc(extra) +
    '</span><span class="expand">数据详情</span></summary><ul>' +
    issues.map(item => '<li>' + esc(item.label) + (item.count === null ? '' : ' · ' + value(item.count) + ' 只') + '</li>').join('') + excludedDetails +
    Object.values(session?.sources || {}).map(label => '<li>' + esc(label) + '</li>').join('') + '</ul>';
  $('capture').textContent = session ? '归档时间 ' + session.captured.slice(0,19).replace('T',' ') + ' CST' : '';
}

function renderBoards(session) {
  const live=state.limitLive && reviewing();
  if (live && state.kind==='reason') {state.kind='concept';state.group='';}
  const reasonMode=state.kind==='reason', reasons=session?.limitReasons;
  const rows = reasonMode ? reasonRankings(session) : (session?.groups || []).filter(row => row.kind === state.kind);
  const industry = state.kind === 'industry';
  for (const btn of $('group-types').querySelectorAll('button')) {
    btn.setAttribute('aria-pressed', btn.dataset.kind === state.kind);
    if (btn.dataset.kind==='reason') btn.hidden=Boolean(live);
  }
  $('board-note').textContent = reasonMode ? (reasons ? '官方原因覆盖 '+reasons.covered+' / '+reasons.total+' 只 · '+
    (reasons.status==='missing_key'?'待配置扶摇 API':'缺档 '+reasons.missing+' 只')+
    (reasons.summaryLimit?' · 单条简析最多 '+reasons.summaryLimit+' 字':'') : '暂无归档') :
    industry ? '面积为涨停家数，色深为有效涨停数（一字板计半）' : '中位涨幅 >0.5% 且样本充足的主线优先';
  $('industry-panel').hidden = !industry;
  $('boards').hidden = industry;
  const focusGroup = document.activeElement?.dataset.group;
  const current = rows.find(row => row.key === state.group);
  $('board-selection').hidden = !current;
  if (current) {
    $('board-selection-label').textContent = (industry ? cleanIndustry(current.name) : current.name) +
      ' · 涨停 ' + current.count + ' 只'+(current.effective==null?'':' · 有效 '+current.effective);
  }
  showReasonSelection(session,current,reasonMode);
  const importHost=$('reason-import');
  if(importHost) {
    importHost.hidden=!(served && reasonMode && reasons?.allowManualImport);
    if (!importHost.hidden && typeof initReasonControls==='function') initReasonControls('import');
  }
  if (reasonMode) {
    $('boards').innerHTML=showReasonRanking(reasons,rows);
    return;
  }
  if (industry) {
    renderIndustryCloud(rows, session);
    return;
  }
  const heads = '<div class="board-head"><span>概念</span><span>均涨幅</span><span>涨停家数 / 占比</span><span>领涨龙</span></div>';
  $('boards').innerHTML = rows.length ? heads + rows.map((row, i) =>
    '<button class="board-item" data-group="' + esc(row.key) + '" aria-pressed="' + (state.group === row.key) + '">' +
    '<span class="board-name"><small class="rank">' + (i + 1) + '</small>' + esc(row.name) +
    (row.pure ? '<small class="theme-tag">主线</small>' : '') +
    (reasons?.conceptHistory?.[row.key]?.length ? '<small class="reason-history-count">近 '+esc(reasons.lookback)+' 日 · '+reasons.conceptHistory[row.key].length+' 条涨停</small>':'')+
    '</span><span class="board-gain ' + (row.average > 0 ? 'up' : row.average < 0 ? 'down' : '') + '">' + pct(row.average) +
    '</span><span class="board-count">' + row.count + ' 只 / ' + (row.ratio == null ? '—' : (100 * row.ratio).toFixed(1) + '%') +
    (Number.isFinite(row.ratio) ? '<span class="board-share" aria-hidden="true"><i style="width:' +
      Math.min(100,Math.max(0,row.ratio*100)) + '%"></i></span>' : '') +
    '</span><span class="board-lead">' + esc(row.leader?.name || '—') + '</span></button>'
  ).join('') : session ? '<div class="empty">' +
    (session.issues.some(item => item.label.includes('通达信')) ? '通达信概念成分待核验。' : '本日未匹配到有确认涨停的概念。') + '</div>' : pending;
  if (focusGroup) [...$('boards').children].find(button => button.dataset.group === focusGroup)?.focus({preventScroll:true});
}

function ladderRows(session, group) {
  const level = new Map();
  for (const row of session?.stocks || []) {
    if (!matchArchiveGroup(row,group,session)) continue;
    if (!level.has(row.streak)) level.set(row.streak, []);
    level.get(row.streak).push(row);
  }
  return [...level.entries()].sort((a,b) => b[0] - a[0]);
}

function renderLadder(session) {
  const full = state.ladderGlobal;
  const activeGroup = full ? '' : state.group;
  const levels = ladderRows(session, activeGroup);
  const leaders = (session?.groups || []).filter(row => row.kind === 'concept');
  const toggle = $('ladder-toggle');
  $('ladder').dataset.full = String(full);
  toggle.setAttribute('aria-expanded', full);
  toggle.textContent = full ? '收起全局' : '全局展开';
  toggle.disabled = !full && !session?.stocks.length;
  $('ladder-note').textContent = full
    ? '全市场 · ' + levels.length + ' 个梯队 · ' + (session?.stocks.length || 0) + ' 只'
    : '按收盘连板高度分组';
  $('clear-ladder').hidden = full || !state.level;
  $('ladder-list').innerHTML = levels.length ? levels.map(([count, rows]) => {
    const isOpen = full || expanded.has(count);
    const visible = isOpen ? rows : rows.slice(0,9);
    const title = '<strong>' + esc(levelName(count)) + '</strong><span>' + rows.length + ' 只</span>';
    const heading = full ? '<div class="level-title">' + title + '</div>' :
      '<button class="level-title" data-level="' + count + '" aria-pressed="' + (state.level === count) +
      '" title="点击筛选这个板位">' + title + '</button>';
    return '<div class="level">' + heading + '<div class="cards">' +
      visible.map(row => {
        const theme = leaders.find(group => group.key === activeGroup && row.groups.includes(group.key)) ||
                      leaders.find(group => group.pure && row.groups.includes(group.key)) ||
                      leaders.find(group => row.groups.includes(group.key));
        const seal = row.onePrice ? '一字' : '换手';
        const ticker = full ? ' <span class="ladder-code">' + esc(row.code) + '</span>' : '';
        return '<button class="stock-card" data-stock="' + esc(row.symbol) + '"><span class="ladder-top"><b>' + esc(row.name) +
          ticker + '</b><span class="badge">' + seal + '</span><em>' + money(row.amount) + '</em></span>' +
          '<span class="ladder-meta"><small title="' + esc(theme?.name || '') + '">' + esc(theme?.name || cleanIndustry(row.industry)) +
          '</small><span>' + esc(row.firstSeal || '首封待核') + '</span><span>' +
          (row.openTimes == null ? '炸板待核' : '炸 ' + row.openTimes) + '</span></span></button>';
      }).join('') +
      (!full && rows.length > 9 ? '<button class="reveal" data-reveal="' + count + '">' + (isOpen ? '收起' : '查看全部 ' + rows.length + ' 只') + '</button>' : '') +
      '</div></div>';
  }).join('') : session ? '<div class="empty">当前筛选下没有已确认的涨停股。</div>' : pending;
}

$('ladder-toggle').addEventListener('click', () => {
  state.ladderGlobal = !state.ladderGlobal;
  renderLadder(selected());
});

function renderStocks(session) {
  const term = search.value.trim().toLowerCase();
  const rows = (session?.stocks || []).filter(row =>
    matchArchiveGroup(row,state.group,session) && (!state.level || row.streak === state.level) &&
    (!market.value || row.market === market.value) && (!term || (row.name + row.code + row.industry).toLowerCase().includes(term))
  );
  if (sort.value === 'amount') rows.sort((a,b) => b.amount - a.amount);
  if (sort.value === 'time') rows.sort((a,b) => (a.firstSeal || '99').localeCompare(b.firstSeal || '99'));
  $('result-count').innerHTML = '显示 <b>' + rows.length + '</b> / ' + (session?.stocks.length || 0) + ' 只';
  const filterText = [];
  const group = (state.kind==='reason'?reasonRankings(session):session?.groups)?.find(row => row.key === state.group);
  if (group) filterText.push(group.kind === 'industry' ? cleanIndustry(group.name) : group.name);
  if (state.level) filterText.push(levelName(state.level));
  $('active-filters').hidden = !filterText.length;
  $('active-filters').innerHTML = '当前筛选 <b>' + esc(filterText.join(' · ')) + '</b>';
  $('stock-rows').innerHTML = rows.length ? rows.map(row =>
    '<tr><td><button class="tname" data-stock="' + esc(row.symbol) + '">' + esc(row.name) + ' <span>' + esc(row.code) +
    '</span></button>'+(session?.limitReasons?.bySymbol?.[row.symbol]?'<details class="row-reason"><summary>'+esc(reasonText(session.limitReasons.bySymbol[row.symbol]))+'</summary>'+evidenceMarkup(session.limitReasons.bySymbol[row.symbol])+'</details>':'')+
    '</td><td><span class="badge">' + esc(rowLevel(row)) + '</span></td><td>' + esc(cleanIndustry(row.industry)) +
    '</td><td class="num">' + esc(price(row.close)) + '</td><td class="up">' + esc(pct(row.change)) +
    '</td><td class="num">' + esc(money(row.amount)) + '</td><td class="num">' + esc(row.firstSeal || '—') +
    '</td><td class="num">' + esc(row.openTimes ?? '—') + '</td></tr>'
  ).join('') : '<tr><td colspan="8" class="empty">' + (session ? '当前筛选下没有符合的涨停股。' : '尚无当日归档。') + '</td></tr>';
}

function renderFilters() {
  const session = selected();
  renderBoards(session);
  renderLadder(session);
  renderStocks(session);
  renderBoardReview(session);
}

function detail(symbol, feed, session = selected(), initialPeriod = 'intraday') {
  if (state.limitLive && typeof liveLimits!=='undefined' && liveLimits?.date && session===liveLimits) {
    openRadarStock(symbol,null,feed,initialPeriod);
    return true;
  }
  const board=session?.boardReview;
  const archived = session?.stocks?.find(item => item.symbol === symbol) ||
    [session?.broken,session?.limitRadar?.broken,session?.limitRadar?.floors,board?.floors,board?.broken,board?.resealed,board?.timeline]
      .map(list=>list?.find(row=>row.symbol===symbol)).find(Boolean);
  const watched = session?.observation?.stocks.find(item => item.symbol === symbol);
  const listed = session?.seatBoard?.find(item => item.symbol === symbol);
  const currentPool = served && watched && typeof wb!=='undefined' && wb.page==='watch' && session.date===data[0]?.date;
  if (archived || watched || listed) openStockDetail({...listed, ...watched, ...archived,
    code:symbol.slice(2), lhb:listed?.lhb || archived?.lhb || watched?.lhb,
    reasonOverlay:session?.limitReasons?.bySymbol?.[symbol] || watched?.reasonOverlay || archived?.reasonOverlay,
    groups: [...new Set([...(archived?.groups || []), ...(watched?.tags || []).map(tag => tag.sector)])]},
    {...session.details?.[symbol],intradayDay:session.date}, currentPool ?
      session.observation.targetDate || session.date : session.date, feed, initialPeriod, watched ? "watch" : "");
  return Boolean(archived || watched || listed);
}

document.querySelector('main').addEventListener('click', (event) => {
  const button = event.target.closest('button');
  if (!button || button.id === 'ladder-toggle') return;
  if (button.dataset.seatView || button.dataset.seatKey) return;
  if (button.closest('#watch,#sprite,#settings,#pulse,#lhb') && !button.dataset.stock) return;
  const {kind, group, level, reveal, stock} = button.dataset;
  if (stock && button.dataset.reasonDay) {
    const frame=selected(), day=button.dataset.reasonDay;
    const entry=frame?.limitReasons?.history?.find(row=>row.symbol===stock && row.date===day);
    if (entry) {
      const historic=data.find(s=>s.date===day);
      return openStockDetail({...entry,reasonOverlay:entry},historic?.details?.[stock] || {},day);
    }
  }
  if (stock) return detail(stock, button.dataset.stockFeed);
  if (button.closest('#reason-import,#board-review')) return;
  if (kind && kind !== state.kind) { state.kind = kind; state.group = ''; state.level = 0; }
  if (group) { state.group = state.group === group ? '' : group; state.level = 0; if (state.kind==='reason') state.ladderGlobal=false; }
  if (level) state.level = state.level === Number(level) ? 0 : Number(level);
  if (reveal) {
    const item = Number(reveal);
    if (expanded.has(item)) expanded.delete(item); else expanded.add(item);
  }
  if (button.id === 'clear-ladder') state.level = 0;
  if (button.id === 'clear-group') { state.group = ''; state.level = 0; }
  if (button.id === 'clear') { state.group = ''; state.level = 0; market.value = ''; search.value = ''; sort.value = 'streak'; }
  renderFilters();
  if (button.id === 'clear-group') $('group-types').querySelector('[aria-pressed="true"]').focus();
});
let archiveRequest = 0;
let archiveLoading = false;
async function selectArchiveDay(day) {
  const version = ++archiveRequest;
  const select = $('trade-day'), status = $('archive-load-status');
  const index = data.findIndex(item => item.date === day);
  if (index < 0) return;
  archiveLoading = served && Boolean(data[index]._stub);
  select.disabled = archiveLoading;
  status.textContent = archiveLoading ? '读取归档中…' : '';
  try {
    if (archiveLoading) {
      const response = await fetch('/session?' + new URLSearchParams({day}), {signal:AbortSignal.timeout(15000)});
      if (!response.ok) throw new Error('读取失败');
      const session = await response.json();
      if (version !== archiveRequest) return;
      if (session.date !== day || session._stub) throw new Error('交易日不符');
      data[index] = session;
    }
  } catch {
    if (version === archiveRequest) {
      select.value = state.day;
      status.textContent = '归档加载失败，可重新选择。';
    }
    return;
  } finally {
    if (version === archiveRequest) {
      archiveLoading = false;
      select.disabled = Boolean(state.limitLive && reviewing());
    }
  }
  status.textContent = '';
  state.day = day;
  state.group = '';
  state.level = 0;
  expanded.clear();
  watchSector = '';
  watchRole = '';
  if(typeof watchReason!=='undefined') watchReason='';
  overview(selected());
  renderFilters();
  renderWatch(selected());
  renderResearch(selected());
  if (typeof syncLimitRadar === 'function') syncLimitRadar(reviewing() ? 'review' : location.hash.slice(1));
}
$('trade-day').addEventListener('change', event => selectArchiveDay(event.target.value));
market.addEventListener('change', () => renderStocks(selected()));
sort.addEventListener('change', () => renderStocks(selected()));
search.addEventListener('input', () => renderStocks(selected()));
