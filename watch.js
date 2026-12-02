let watchSector = '';
const watchSectors = $('watch-sectors');

function renderWatch(session) {
  const pool = session?.observation;
  $('watch-date').textContent = pool ? '盯盘日 ' + pool.targetDate + ' · ' + pool.stocks.length + ' 只（已去重）' +
    (pool.filters ? ' · ' + (pool.filters.excludeLoss ? '剔除亏损股' : '包含亏损股') + ' · ' +
     (pool.filters.excludeStar ? '剔除科创板' : '包含科创板') : ' · 旧版选池规则') : '';
  $('watch-empty').hidden = Boolean(pool);
  $('watch-content').hidden = !pool;
  $('watch-export').hidden = !pool;
  if (!pool) return;

  const labels = new Map(pool.sectors.map(sector => [sector.key, sector.kind === 'industry' ? cleanIndustry(sector.name) : sector.name]));
  const focused = watchSectors.contains(document.activeElement) ? document.activeElement.dataset.watchSector : undefined;
  watchSectors.innerHTML = '<button type="button" data-watch-sector="" aria-pressed="' + !watchSector +
    '"><strong>全部</strong><small>' + pool.stocks.length + ' 只入池</small></button>' + pool.sectors.map(sector =>
    '<button type="button" data-watch-sector="' + esc(sector.key) + '" aria-pressed="' + (watchSector === sector.key) + '">' +
    '<strong title="' + esc(labels.get(sector.key)) + '">' + esc(labels.get(sector.key)) + '</strong><small>' +
    (sector.kind === 'concept' ? '概念' : '行业') + ' · ' + sector.count + ' 涨停 · ' + sector.codes.length + ' 入池</small></button>'
  ).join('');
  if (focused !== undefined) [...watchSectors.children].find(button => button.dataset.watchSector === focused)?.focus({preventScroll:true});
  $('watch-issues').hidden = !pool.issues.length;
  $('watch-issues').querySelector('ul').innerHTML = pool.issues.map(issue => '<li>' + esc(issue) + '</li>').join('');
  const rows = pool.stocks.filter(stock => !watchSector || stock.tags.some(tag => tag.sector === watchSector));
  $('watch-rows').innerHTML = rows.length ? rows.map(stock => {
    const tags = watchSector ? stock.tags.filter(tag => tag.sector === watchSector) : stock.tags;
    const name = esc(stock.name) + ' <span>' + esc(stock.code) + '</span>';
    const stockCell = '<button class="tname" data-stock="' + esc(stock.symbol) + '">' + name + '</button>';
    return '<tr><td>' + stockCell + '</td><td><div class="watch-tags">' + tags.map(tag => '<span class="watch-tag" data-role-label="' +
      esc(tag.role) + '">' + esc(tag.role) + (watchSector ? '' : ' · ' + esc(labels.get(tag.sector))) + '</span>').join('') +
      '</div></td><td class="up">' + pct(stock.change) + '</td><td class="num">' + (stock.turnover == null ? '—' : stock.turnover.toFixed(2) + '%') +
      '</td><td class="num">' + (stock.activity == null ? '—' : stock.activity.toFixed(2) + '×') +
      '</td><td class="num">' + money(stock.medianAmount20) + '</td><td class="num">' +
      esc(stock.firstSeal || '—') + ' / ' + esc(stock.openTimes ?? '—') + (stock.minuteSealEstimate ? '（分钟估算）' : '') + '</td></tr>';
  }).join('') : '<tr><td class="empty" colspan="7">该范围内没有通过筛选的股票。</td></tr>';
}

watchSectors.addEventListener('click', event => {
  const button = event.target.closest('[data-watch-sector]');
  if (!button) return;
  watchSector = button.dataset.watchSector;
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
