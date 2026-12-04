let watchSector = '';
let watchRole = '';
let adjustingWatch = false;
let watchLookupDay = '';
let watchLookupSequence = 0;
let watchLookupTimer;
const watchAddInput = $('watch-add-code');
const watchLookupList = $('watch-lookup-list');
const watchSectors = $('watch-sectors');
const roleOf = stock => stock.primaryRole || stock.tags?.[0]?.role;
const watchActivity = stock => Number.isFinite(stock.volumeRatio) ? stock.volumeRatio : stock.activity;
const watchLabels = pool => new Map(pool.sectors.map(sector =>
  [sector.key, sector.kind === 'industry' ? cleanIndustry(sector.name) : sector.name]));

function renderWatch(session) {
  const pool = session?.observation;
  $('watch-date').textContent = pool ? '盯盘日 ' + pool.targetDate + ' · ' + pool.stocks.length + ' 只（已去重）' +
    (pool.roles ? ' · 四维观察池' : ' · 旧版选池规则') : '';
  $('watch-empty').hidden = Boolean(pool);
  $('watch-content').hidden = !pool;
  $('watch-export').hidden = !pool;
  $('watch-adjust-form').hidden = !served || !pool;
  $('watch-adjust-heading').hidden = !served;
  const day = pool?.targetDate || '';
  if (watchLookupDay !== day) {
    watchLookupDay = day;
    watchAddInput.value = '';
    $('watch-adjust-status').textContent = '';
    clearWatchLookup();
  }
  if (!pool) return;

  const labels = watchLabels(pool);
  const roles = [...new Set([...(pool.roles || []), ...pool.stocks.map(roleOf)].filter(Boolean))];
  $('watch-roles').innerHTML = ['',...roles].map(role=>'<button type="button" data-watch-role="'+esc(role)+
    '" aria-pressed="'+(role===watchRole)+'"><strong>'+esc(role||'全部分组')+'</strong><small>'+
    (role ? pool.stocks.filter(stock=>roleOf(stock)===role).length : pool.stocks.length)+' 只</small></button>').join('');
  const focused = watchSectors.contains(document.activeElement) ? document.activeElement.dataset.watchSector : undefined;
  watchSectors.innerHTML = '<button type="button" data-watch-sector="" aria-pressed="' + !watchSector +
    '"><strong>全部</strong><small>' + pool.stocks.length + ' 只入池</small></button>' + pool.sectors.map(sector =>
    '<button type="button" data-watch-sector="' + esc(sector.key) + '" aria-pressed="' + (watchSector === sector.key) + '">' +
    '<strong title="' + esc(labels.get(sector.key)) + '">' + esc(labels.get(sector.key)) + '</strong><small>' +
    ({concept:'概念',industry:'行业',focus:'观察'}[sector.kind] || '') + ' · ' + sector.count + ' 涨停 · ' + sector.codes.length + ' 入池</small></button>'
  ).join('');
  if (focused !== undefined) [...watchSectors.children].find(button => button.dataset.watchSector === focused)?.focus({preventScroll:true});
  $('watch-issues').hidden = !pool.issues.length;
  $('watch-issues').querySelector('ul').innerHTML = pool.issues.map(issue => '<li>' + esc(issue) + '</li>').join('');
  renderWatchRows(pool, labels);
}

function renderWatchRows(pool, labels = pool && watchLabels(pool)) {
  if (!pool) return;
  const term = $('watch-search').value.trim().toLowerCase(), sort = $('watch-sort').value;
  const rows = pool.stocks.filter(stock => (!watchRole || roleOf(stock)===watchRole)
    && (!watchSector || stock.tags.some(tag => tag.sector === watchSector))
    && (!term || (stock.name + ' ' + stock.code).toLowerCase().includes(term)));
  if (sort) {
    const field = sort==='activity' ? watchActivity : stock=>stock[sort];
    rows.sort((a,b) => Number(Boolean(b.pinned))-Number(Boolean(a.pinned)) || compareNumbers(field(a),field(b)));
  }
  $('watch-count').textContent = '显示 ' + rows.length + ' / ' + pool.stocks.length + ' 只';
  $('watch-rows').innerHTML = rows.length ? rows.map(stock => {
    const role = roleOf(stock);
    const sectors = [...new Set(stock.tags.map(tag=>tag.sector))].filter(sector=>sector.startsWith('concept:'));
    if (watchSector && sectors.includes(watchSector)) sectors.unshift(sectors.splice(sectors.indexOf(watchSector),1)[0]);
    const concepts = sectors.map(key=>labels.get(key) || key.slice('concept:'.length));
    const roleTitle = [stock.catalystReason,stock.swapSurvivor && stock.advance+' 换手活口'].filter(Boolean).join(' · ');
    const badges = (role ? '<span class="watch-tag" data-role-label="'+esc(role)+'" title="'+esc(roleTitle)+'">'+esc(role)+'</span>' : '')+
      concepts.slice(0,2).map(name=>'<span class="watch-tag" data-concept>'+esc(name)+'</span>').join('')+
      (concepts.length>2?'<span class="watch-tag" data-concept title="'+esc(concepts.slice(2).join('、'))+'">+'+(concepts.length-2)+'</span>':'');
    const name = esc(stock.name) + ' <span>' + esc(stock.code) + '</span>';
    const stockCell = '<button class="tname" data-stock="' + esc(stock.symbol) + '">' + name + '</button>'+
      (stock.swapSurvivor?'<small class="watch-stock-note">'+esc(stock.advance)+' 换手活口</small>':'')+
      (stock.catalystReason?'<small class="watch-stock-note">'+esc(stock.catalystReason)+'</small>':'');
    const pin = stock.primaryRole === '手动自选' ? '' :
      '<button type="button" class="reset action-ghost" data-watch-action="'+(stock.pinned?'unpin':'pin')+
      '" data-code="'+esc(stock.code)+'">'+(stock.pinned?'取消置顶':'置顶')+'</button>';
    const actions = served ? '<td><div class="watch-row-actions">'+pin+'<button type="button" class="reset action-ghost" data-watch-action="remove" data-code="'+
      esc(stock.code)+'">移出</button></div></td>' : '';
    const activity = watchActivity(stock);
    return '<tr><td>' + stockCell + '</td><td><div class="watch-tags">' + badges +
      '</div></td><td class="' + (stock.change > 0 ? 'up' : stock.change < 0 ? 'down' : '') + '">' + pct(stock.change) + '</td><td class="num">' + (stock.turnover == null ? '—' : stock.turnover.toFixed(2) + '%') +
      '</td><td class="num">' + (Number.isFinite(activity) ? activity.toFixed(2) + '×' : '—') +
      '</td><td class="num">' + money(stock.amount) + '</td><td class="num">' +
      esc(stock.firstSeal || '—') + ' / ' + esc(stock.openTimes ?? '—') + (stock.minuteSealEstimate ? '（分钟估算）' : '') +
      '</td><td>'+lhbBadges(stock.lhb)+'</td>'+actions+'</tr>';
  }).join('') : '<tr><td class="empty" colspan="'+(served?9:8)+'">该范围内没有通过筛选的股票。</td></tr>';
}

async function changeWatch(action, code) {
  const session = selected(), status = $('watch-adjust-status');
  if (!session?.observation || adjustingWatch) return false;
  adjustingWatch = true;
  status.textContent = '正在保存…';
  try {
    session.observation = await workbenchRequest('/watch-adjustment',{day:session.observation.targetDate, code, action});
    if (session === selected()) {
      if (action === 'add') { watchRole=''; watchSector=''; }
      renderWatch(session);
      status.textContent = '已保存';
    }
    return true;
  } catch (error) {
    status.textContent = error.message;
    return false;
  } finally { adjustingWatch = false; }
}

function clearWatchLookup() {
  clearTimeout(watchLookupTimer);
  watchLookupSequence++;
  watchLookupList.hidden = true;
  watchLookupList.innerHTML = '';
}

async function lookupWatchStocks() {
  const day = selected()?.observation?.targetDate, term = watchAddInput.value.trim();
  if (!day || !term) return null;
  const sequence = ++watchLookupSequence;
  const status = $('watch-adjust-status');
  const current = () => sequence === watchLookupSequence && day === selected()?.observation?.targetDate
    && term === watchAddInput.value.trim();
  try {
    const rows = await workbenchRequest('/watch-lookup?'+new URLSearchParams({day,q:term}));
    if (!current()) return null;
    watchLookupList.innerHTML = rows.map(row => '<li><button type="button" data-watch-lookup="'+esc(row.code)+
      '"><strong>'+esc(row.name)+'</strong><small>'+esc(row.code+' · '+row.market)+'</small></button></li>').join('');
    watchLookupList.hidden = !rows.length;
    status.textContent = rows.length ? '' : '未找到可加入的股票';
    return rows;
  } catch (error) {
    if (current()) status.textContent = error.message;
    return null;
  }
}

function queueWatchLookup(event) {
  if (event.isComposing) return;
  clearWatchLookup();
  $('watch-adjust-status').textContent = '';
  if (watchAddInput.value.trim()) watchLookupTimer = setTimeout(lookupWatchStocks, 180);
}

watchAddInput.addEventListener('input', queueWatchLookup);
watchAddInput.addEventListener('compositionend', queueWatchLookup);
watchAddInput.addEventListener('keydown', event => {
  if (event.key === 'Escape') clearWatchLookup();
});
watchLookupList.addEventListener('click', event => {
  const choice = event.target.closest('[data-watch-lookup]');
  if (!choice) return;
  watchAddInput.value = choice.dataset.watchLookup;
  clearWatchLookup();
  watchAddInput.focus();
});

$('watch-adjust-form').addEventListener('submit', async event => {
  event.preventDefault();
  const term = watchAddInput.value.trim().normalize('NFKC');
  if (!term || adjustingWatch) return;
  clearWatchLookup();
  let code = term;
  if (!/^[0-9]{6}$/.test(code)) {
    const rows = await lookupWatchStocks();
    if (!rows?.length) return;
    const exact = rows.filter(row => row.exact);
    if (exact.length !== 1) {
      $('watch-adjust-status').textContent = '请选择匹配的股票，再点加入自选';
      return;
    }
    code = exact[0].code;
    clearWatchLookup();
  }
  const input = watchAddInput.value;
  if (await changeWatch('add',code) && watchAddInput.value === input) watchAddInput.value = '';
});
$('watch-rows').addEventListener('click', event => {
  const button=event.target.closest('[data-watch-action]');
  if (button) changeWatch(button.dataset.watchAction,button.dataset.code);
});

$('watch-roles').addEventListener('click', event => {
  const button=event.target.closest('[data-watch-role]');
  if (!button) return;
  watchRole=button.dataset.watchRole;
  renderWatch(selected());
});

watchSectors.addEventListener('click', event => {
  const button = event.target.closest('[data-watch-sector]');
  if (!button) return;
  watchSector = button.dataset.watchSector;
  renderWatch(selected());
});

$('watch-search').addEventListener('input', () => renderWatchRows(selected()?.observation));
$('watch-sort').addEventListener('change', () => renderWatchRows(selected()?.observation));
$('watch-clear').addEventListener('click', () => {
  watchRole=''; watchSector='';
  $('watch-search').value=''; $('watch-sort').value='';
  renderWatch(selected());
});

$('watch-export').addEventListener('click', () => {
  const pool = selected()?.observation;
  if (!pool) return;
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([JSON.stringify(pool, null, 2)], {type:'application/json'}));
  link.download = '观察池-' + pool.targetDate + '.json';
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
});
