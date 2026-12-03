let watchSector = '';
let watchRole = '';
let adjustingWatch = false;
const watchSectors = $('watch-sectors');
const roleOf = stock => stock.primaryRole || stock.tags[0]?.role;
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
  if (!pool) return;

  const labels = watchLabels(pool);
  const roles = pool.roles || [...new Set(pool.stocks.map(roleOf))].filter(Boolean);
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
  if (sort) rows.sort((a,b) => Number(Boolean(b.pinned))-Number(Boolean(a.pinned)) || compareNumbers(a[sort],b[sort]));
  $('watch-count').textContent = '显示 ' + rows.length + ' / ' + pool.stocks.length + ' 只';
  $('watch-rows').innerHTML = rows.length ? rows.map(stock => {
    const tags = watchSector ? stock.tags.filter(tag => tag.sector === watchSector) : stock.tags;
    const name = esc(stock.name) + ' <span>' + esc(stock.code) + '</span>';
    const stockCell = '<button class="tname" data-stock="' + esc(stock.symbol) + '">' + name + '</button>';
    const pin = stock.primaryRole === '手动自选' ? '' :
      '<button type="button" class="reset" data-watch-action="'+(stock.pinned?'unpin':'pin')+
      '" data-code="'+esc(stock.code)+'">'+(stock.pinned?'取消置顶':'置顶')+'</button>';
    const actions = served ? '<td><div class="watch-row-actions">'+pin+'<button type="button" class="reset" data-watch-action="remove" data-code="'+
      esc(stock.code)+'">移出</button></div></td>' : '';
    return '<tr><td>' + stockCell + '</td><td><div class="watch-tags">' + tags.map(tag => '<span class="watch-tag" data-role-label="' +
      esc(tag.role) + '">' + esc(tag.role) + (watchSector ? '' : ' · ' + esc(labels.get(tag.sector))) + '</span>').join('') +
      (stock.swapSurvivor ? '<span class="watch-tag">'+esc(stock.advance)+' 换手活口</span>' : '') +
      '</div></td><td class="' + (stock.change > 0 ? 'up' : stock.change < 0 ? 'down' : '') + '">' + pct(stock.change) + '</td><td class="num">' + (stock.turnover == null ? '—' : stock.turnover.toFixed(2) + '%') +
      '</td><td class="num">' + (stock.activity == null ? '—' : stock.activity.toFixed(2) + '×') +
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

$('watch-adjust-form').addEventListener('submit', async event => {
  event.preventDefault();
  const input = $('watch-add-code');
  if (await changeWatch('add',input.value)) input.value='';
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
