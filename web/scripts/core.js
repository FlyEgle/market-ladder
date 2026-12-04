const data = JSON.parse(document.getElementById('data').textContent);
const served = document.documentElement.dataset.served === 'true';
const $ = (id) => document.getElementById(id);
const market = $('markets'), search = $('search'), sort = $('sort');
let state = { day: data[0]?.date, kind:'concept', group:'', level:0, ladderGlobal:false };
const expanded = new Set();
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const value = (n) => typeof n === 'number' ? n.toLocaleString('zh-CN', {maximumFractionDigits:0}) : '—';
const money = (n) => typeof n !== 'number' ? '—' : Math.abs(n) >= 1e8 ? (n / 1e8).toFixed(2) + ' 亿' : (n / 1e4).toFixed(2) + ' 万';
const price = (n) => typeof n === 'number' ? n.toFixed(2) : '—';
const pct = (n) => typeof n === 'number' ? (n >= 0 ? '+' : '') + n.toFixed(2) + '%' : '—';
const cleanIndustry = (name) => (name || '').replace(/^[A-Z]\d{2}\s*/, '') || '—';
let liveLimits = null;
const reviewing = () => !['#watch','#catalyst','#sprite','#settings','#lhb'].includes(location.hash);
const selected = () => state.limitLive && reviewing() ? liveLimits : data.find((item) => item.date === state.day);
const levelName = (count) => count === 1 ? '首板' : count + '连板';
const rowLevel = (row) => row.streakLowerBound ? row.streak + '+板' : levelName(row.streak);
const pending = '<div class="empty">尚无当日归档。</div>';

$('trade-day').innerHTML = data.length ? data.map(item => '<option value="' + esc(item.date) + '">' + esc(item.date) + '</option>').join('') : '<option>暂无交易日</option>';

function syncNav() {
  const target = location.hash || '#overview';
  const page = ['#watch','#catalyst','#sprite','#settings','#lhb'].includes(target) ? target.slice(1) : 'review';
  const dateSlot = $((({watch:'watch-date-slot',lhb:'lhb-date-slot'})[page]) || 'review-date-slot');
  const archiveDate = $('archive-date-control');
  if (dateSlot && archiveDate.parentElement !== dateSlot) dateSlot.append(archiveDate);
  document.querySelectorAll('[data-page]').forEach(block => { block.hidden = block.dataset.page !== page; });
  document.querySelectorAll('.top nav a').forEach(item => {
    const active = item.hash === (page === 'review' ? '#overview' : target);
    item.classList.toggle('current', active);
    if (active) item.setAttribute('aria-current', 'location'); else item.removeAttribute('aria-current');
  });
  if (page === 'review' && state.kind === 'industry') renderBoards(selected());
  if (page === 'review') renderResearch(selected());
  if (target === '#stocks' || target === '#sectors' || target === '#ladder') $(target.slice(1))?.scrollIntoView();
  else window.scrollTo(0,0);
  openWorkbenchPage(page);
  if (typeof syncLimitRadar === 'function') syncLimitRadar(page);
}
