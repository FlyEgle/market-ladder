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
const clusterRole = '产业潜伏核心';
const hasWatchRole = (stock,role) => roleOf(stock)===role ||
  (role===clusterRole && stock.tags?.some(tag=>tag.role===clusterRole));
const basketName = group => group.key?.startsWith('industry:') ? cleanIndustry(group.name) : group.name;
const watchActivity = stock => Number.isFinite(stock.volumeRatio) ? stock.volumeRatio : stock.activity;
const watchLabels = pool => new Map(pool.sectors.map(sector =>
  [sector.key, sector.kind === 'industry' || sector.key.startsWith('cluster:industry:') ? cleanIndustry(sector.name) : sector.name]));

const rotationView = {day:'', group:'', page:0, mode:'重点信号', busy:false};
const rotationValue = (n,field) => !Number.isFinite(n) ? '·' :
  field==='relVolRatio' ? n.toFixed(2)+'×' : field==='ma20Breadth' ? (100*n).toFixed(0)+'%' : n.toFixed(2)+'%';

const curatedMode = '精选产业篮子';
const rotationStates = ['重点信号','承接确认','潜伏异动',curatedMode,'全部'];
const stateRank = g => g.state==='承接确认' ? 0 : g.state==='潜伏异动' ? 1 : 2;
const badgeTone = s => s==='承接确认' ? 'hot' : s==='潜伏异动' ? 'warm' : 'neutral';
const stateBadge = s => '<span class="signal-badge" data-tone="'+badgeTone(s)+'">'+esc(s==='UNKNOWN'?'覆盖不足':s)+'</span>';

function coreCards(group, pool) {
  if (!group) return '';
  const stocks=new Map((pool?.stocks || []).map(s=>[s.symbol,s]));
  const matches=m=>stocks.get(m.symbol)?.tags?.some(t=>t.sector==='cluster:'+group.key);
  const canAdd=served && Boolean(pool), top=group.members.slice(0,3);
  const header='<div class="rotation-core-head"><h3>'+esc(basketName(group))+' · '+group.members.length+
    ' 只核心股 '+stateBadge(group.state)+'</h3>'+
    (canAdd && top.length?'<button type="button" class="reset action-primary" data-rotation-add="" '+
      (top.every(matches)?'disabled':'')+'>前 3 只加入次日观察池</button>':'')+'</div>';
  const registry=group.registryMembers || [];
  const roster=group.researchOnly ? '<details class="curated-roster"><summary>研究成分 '+registry.length+
    ' 只 · 当日可计量 '+(group.covered ?? 0)+' 只 · 名单版本 '+esc(group.membersVersion)+'</summary>'+
    '<div class="table-wrap"><table><thead><tr><th>股票</th><th>角色</th><th>业务节点</th></tr></thead><tbody>'+
    registry.map(m=>'<tr><td>'+esc(m.name)+' '+esc(m.code)+'</td><td>'+esc(m.roleLabel || m.role)+'</td><td>'+
      esc(m.nodeLabel || m.node)+'</td></tr>').join('')+'</tbody></table></div></details>' : '';
  const note=group.coverageNote?'<p class="panel-note">'+esc(group.coverageNote)+'</p>':'';
  return header+note+'<div class="rotation-core-list">'+group.members.map(m=>{
    const member=matches(m), held=stocks.has(m.symbol);
    const action=member?'已入本篮子':held?'已在观察池 · 关联本篮子':'加入次日观察池';
    return '<article><header><strong>'+esc(m.name)+' <small>'+esc(m.code)+'</small></strong><b class="'+
      (m.change>0?'up':m.change<0?'down':'')+'">'+rotationValue(m.change,'excess')+'</b></header>'+
      '<div class="core-facts"><span>量比 '+rotationValue(m.volRatio,'relVolRatio')+'</span><span>'+
      (m.aboveMA20==null?'MA20 待补':m.aboveMA20?'MA20 上方':'MA20 下方')+'</span></div>'+
      (m.role?'<div class="core-facts"><span>'+esc(m.roleLabel || m.role)+'</span><span>'+esc(m.nodeLabel || m.node)+'</span></div>':'')+
      (canAdd?'<button type="button" class="reset core-action" data-link="'+(held&&!member)+'" data-rotation-add="'+esc(m.code)+'" '+
        (member?'disabled':'')+'>'+action+'</button>':'')+'</article>';
  }).join('')+'</div>'+roster;
}

let qualificationSelected = false;
let qualificationModule;
let qualificationSession;
let qualificationRequest = 0;
async function renderQualification(session, force=false) {
  if (!served || !qualificationSelected || !$('rotation-panel').open || !session?.date) return;
  if (!force && qualificationSession === session) return;
  qualificationSession = session;
  const version = ++qualificationRequest, host = $('qualification-results');
  $('qualification-search').oninput = null;
  $('qualification-collect').disabled = true;
  $('qualification-collect').onclick = null;
  $('qualification-observation').hidden = true;
  $('qualification-action-status').textContent = '';
  $('qualification-hints').textContent = '';
  host.textContent = '正在读取所选交易日的资格证据…';
  $('qualification-meta').textContent = '';
  try {
    qualificationModule ||= import('/assets/qualification.js').catch(error=>{qualificationModule=null;throw error;});
    const [module, report] = await Promise.all([qualificationModule,
      workbenchRequest('/qualification?'+new URLSearchParams({day:session.date}), undefined, 30000)]);
    if (version !== qualificationRequest) return;
    if (report.day !== session.date) throw Error('返回的归档日期与所选日期不一致');
    module.showQualifications(report, $, esc, {
      request: workbenchRequest,
      current: () => version === qualificationRequest && qualificationSelected && selected()?.date === report.day,
      reload: () => renderQualification(session, true)
    });
  } catch(error) {
    if (version === qualificationRequest) host.textContent = '资格卡读取失败，点击「重新核验」可重试。'+error.message;
  }
}
$('qualification-switch')?.addEventListener('click', event=>{
  const view = event.target.closest('[data-rotation-view]')?.dataset.rotationView;
  if (!view || !['matrix','qualification'].includes(view)) return;
  qualificationSelected = view === 'qualification';
  if (!qualificationSelected) { qualificationRequest++; qualificationSession=null; }
  $('rotation-standard-view').hidden = qualificationSelected;
  $('qualification-view').hidden = !qualificationSelected;
  $('rotation-matrix-tab').setAttribute('aria-pressed', String(!qualificationSelected));
  $('rotation-qualification-tab').setAttribute('aria-pressed', String(qualificationSelected));
  renderRotation(selected());
});
$('qualification-refresh')?.addEventListener('click', ()=>renderQualification(selected(), true));

function renderRotation(session) {
  if (qualificationSelected) {renderQualification(session);return;}
  const rotation=session?.clusterRotation, groups=rotation?.clusters || [];
  const windowDays=(rotation?.dates || []).slice(-15);
  const archived=new Set(rotation?.archivedDates || windowDays);
  const available=windowDays.filter(d=>archived.has(d));
  const days=$('rotation-show-gaps').checked ? windowDays : available;
  const gaps=windowDays.filter(d=>!archived.has(d));
  $('rotation-gap-control').hidden=!gaps.length;
  const gapLabel=gaps.length && gaps.length>1 && gaps.every((d,i)=>d===windowDays[i])
    ? gaps[0].slice(5)+' 至 '+gaps.at(-1).slice(5) : gaps.map(d=>d.slice(5)).join('、');
  if (rotationView.day!==session?.date) {
    Object.assign(rotationView,{day:session?.date,group:'',page:0});
    $('rotation-status').textContent='';
  }
  const count=s=>groups.filter(g=>g.state===s).length;
  $('rotation-summary').textContent=groups.length ? '承接确认 '+count('承接确认')+' · 潜伏异动 '+count('潜伏异动')+
    ' · 全市场涨跌中位数 '+rotationValue(rotation.marketMedianRet,'excess')+' · 全市场量比中位数 '+
    rotationValue(rotation.marketMedianVolRatio,'relVolRatio')+
    (Number.isInteger(rotation.fullVolumeSample)?'（完整 20 日 '+rotation.fullVolumeSample+' / '+rotation.volumeSample+' 只）':'')+
    ' · 已有板块归档 '+available.length+' / '+windowDays.length+' 个交易日'+
    (gaps.length?'（'+gapLabel+' 缺当日板块归档）':'')+
    (rotation.origin==='archive-replay'?' · 按当日归档回算':'') : '该交易日暂无动态篮子归档';
  if (!$('rotation-panel').open) return;
  const mode=rotationView.mode, focus=mode==='重点信号';
  const matchesMode=(g,m)=>m===curatedMode ? g.key.startsWith('curated:') :
    m==='全部' || (m==='重点信号'?stateRank(g)<2:g.state===m);
  $('rotation-filters').innerHTML=rotationStates.map(m=>'<button type="button" class="reset" data-rotation-mode="'+m+
    '" aria-pressed="'+(mode===m)+'">'+m+' ('+groups.filter(g=>matchesMode(g,m)).length+')</button>').join('');
  const query=$('rotation-search').value.trim();
  const filtered=groups.filter(g=>matchesMode(g,mode) && (g.name.includes(query) || basketName(g).includes(query)));
  filtered.sort((a,b)=>(focus ? stateRank(a)-stateRank(b) : 0) ||
    (b.excess ?? -Infinity)-(a.excess ?? -Infinity) || a.key.localeCompare(b.key));
  const size=focus || mode===curatedMode ? Math.max(1,filtered.length) : 20;
  const pages=Math.max(1,Math.ceil(filtered.length/size));
  rotationView.page=Math.max(0,Math.min(rotationView.page,pages-1));
  $('rotation-count').textContent=filtered.length+' 个板块'+(pages>1?' · '+(rotationView.page+1)+' / '+pages:'');
  $('rotation-prev').hidden=$('rotation-next').hidden=pages<=1;
  $('rotation-prev').disabled=rotationView.page===0;
  $('rotation-next').disabled=rotationView.page===pages-1;
  const visible=filtered.slice(size*rotationView.page,size*(rotationView.page+1));
  if (!visible.some(g=>g.key===rotationView.group)) rotationView.group=visible[0]?.key || '';
  const field=$('rotation-metric').value || 'excess';
  const rows=visible.map(g=>{
    const cells=new Map(g.history.map(r=>[r.day,r[field]]));
    return '<tr><th scope="row"><button type="button" class="tname" data-rotation-group="'+esc(g.key)+'" aria-pressed="'+(g.key===rotationView.group)+'">'+esc(basketName(g))+'</button>'+stateBadge(g.state)+'</th>'+days.map(d=>{
        const v=cells.get(d), mid=field==='relVolRatio' ? 1 : field==='ma20Breadth' ? 0.5 : 0;
        const hint=Number.isFinite(v)?'':archived.has(d)?' title="当日无该板块读数或有效核心股样本不足"':' title="缺少当日板块归档"';
        const scale=field==='excess' ? 6 : field==='relVolRatio' ? .65 : .5;
        const intensity=Number.isFinite(v) && v!==mid ? ' style="--cell-heat:'+Math.round(5+18*Math.min(1,Math.abs(v-mid)/scale))+'%"' : '';
        return '<td'+intensity+hint+' class="'+(!Number.isFinite(v)?'missing':v>mid?'up':v<mid?'down':'')+'">'+rotationValue(v,field)+'</td>';
      }).join('')+'</tr>';
  });
  $('rotation-matrix').innerHTML=rows.length ? '<table><thead><tr><th>动态板块</th>'+days.map(d=>'<th>'+esc(d.slice(5))+'</th>').join('')+
    '</tr></thead><tbody>'+rows.join('')+'</tbody></table>' : '<p class="panel-note">当前筛选无板块</p>';
  $('rotation-members').innerHTML=coreCards(visible.find(g=>g.key===rotationView.group),session?.observation);
}

async function addRotationStocks(code) {
  const session=selected(), day=session?.observation?.targetDate, cluster=rotationView.group;
  if (!served || !day || !cluster || rotationView.busy) return;
  rotationView.busy=true;
  try {
    session.observation=await workbenchRequest('/cluster-watch',{day,cluster,...(code?{code}:{})});
    if (session===selected()) {
      renderWatch(session);
      $('rotation-status').textContent='已更新次日观察池';
    }
  } catch(error) { $('rotation-status').textContent=error.message; }
  finally { rotationView.busy=false; }
}

$('rotation-filters').addEventListener('click',event=>{
  const mode=event.target.closest('[data-rotation-mode]')?.dataset.rotationMode;
  if (!rotationStates.includes(mode)) return;
  Object.assign(rotationView,{mode,page:0,group:''});
  renderRotation(selected());
});
$('rotation-panel').addEventListener('toggle',()=>renderRotation(selected()));
$('rotation-matrix').addEventListener('click',e=>{
  const button=e.target.closest('[data-rotation-group]');
  if (button) { rotationView.group=button.dataset.rotationGroup; renderRotation(selected()); }
});
$('rotation-members').addEventListener('click',e=>{
  const button=e.target.closest('[data-rotation-add]');
  if (button) addRotationStocks(button.dataset.rotationAdd);
});
$('rotation-show-gaps').addEventListener('change',()=>renderRotation(selected()));
$('rotation-metric').addEventListener('change',()=>renderRotation(selected()));
$('rotation-search').addEventListener('input',()=>{rotationView.page=0;renderRotation(selected());});
for (const [id,delta] of [['rotation-prev',-1],['rotation-next',1]]) $(id).addEventListener('click',()=>{
  rotationView.page+=delta;renderRotation(selected());
});

function renderWatch(session) {
  renderRotation(session);
  if (typeof showWatchDirections === 'function') showWatchDirections(session);
  const pool = session?.observation;
  $('watch-date').textContent = pool ? '盯盘日 ' + pool.targetDate + ' · ' + pool.stocks.length + ' 只（已去重）' +
    (pool.roles?.includes('产业潜伏核心') ? ' · 产业潜伏核心 '+pool.stocks.filter(s=>hasWatchRole(s,clusterRole)).length+' 只' :
      pool.roles ? ' · 四维观察池' : ' · 旧版选池规则') : '';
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
    (role ? pool.stocks.filter(stock=>hasWatchRole(stock,role)).length : pool.stocks.length)+' 只</small></button>').join('');
  const focused = watchSectors.contains(document.activeElement) ? document.activeElement.dataset.watchSector : undefined;
  const eligible=pool.stocks.filter(s=>!watchRole || hasWatchRole(s,watchRole));
  const counts=new Map();
  for (const stock of eligible) for (const key of new Set((stock.tags||[]).map(t=>t.sector))) counts.set(key,(counts.get(key)||0)+1);
  watchSectors.innerHTML = '<button type="button" data-watch-sector="" aria-pressed="'+!watchSector+
    '"><strong>全部</strong><small>'+eligible.length+' 只入池</small></button>'+pool.sectors.map(sector=>{
      const n=counts.get(sector.key)||0, name=esc(labels.get(sector.key));
      const caption=sector.kind==='cluster'?'核心篮子':({concept:'概念',industry:'行业',focus:'观察'}[sector.kind] || '')+' · '+sector.count+' 涨停';
      return '<button type="button" data-watch-sector="'+esc(sector.key)+'" data-empty="'+(n===0)+'" aria-pressed="'+
        (watchSector===sector.key)+'"><strong title="'+name+'">'+(sector.kind==='cluster'?'潜伏 · ':'')+name+
        '</strong><small>'+caption+' · '+n+' 入池</small></button>';
    }).join('');
  if (focused !== undefined) [...watchSectors.children].find(button => button.dataset.watchSector === focused)?.focus({preventScroll:true});
  $('watch-issues').hidden = !pool.issues.length;
  $('watch-issues').querySelector('ul').innerHTML = pool.issues.map(issue => '<li>' + esc(issue) + '</li>').join('');
  renderWatchRows(pool, labels);
}

function renderWatchRows(pool, labels = pool && watchLabels(pool)) {
  if (!pool) return;
  const term = $('watch-search').value.trim().toLowerCase(), sort = $('watch-sort').value;
  const rows = pool.stocks.filter(stock => (!watchRole || hasWatchRole(stock,watchRole))
    && (!watchSector || stock.tags.some(tag => tag.sector === watchSector))
    && (!term || (stock.name + ' ' + stock.code).toLowerCase().includes(term)));
  if (sort) {
    const field = sort==='activity' ? watchActivity : stock=>stock[sort];
    rows.sort((a,b) => Number(Boolean(b.pinned))-Number(Boolean(a.pinned)) || compareNumbers(field(a),field(b)));
  }
  $('watch-count').textContent = '显示 ' + rows.length + ' / ' + pool.stocks.length + ' 只';
  $('watch-rows').innerHTML = rows.length ? rows.map(stock => {
    const role = roleOf(stock);
    const sectors = [...new Set(stock.tags.map(tag=>tag.sector))].filter(sector=>/^(concept|cluster):/.test(sector));
    if (watchSector && sectors.includes(watchSector)) sectors.unshift(sectors.splice(sectors.indexOf(watchSector),1)[0]);
    const concepts = [...new Set(sectors.map(key=>labels.get(key) || key.split(':').at(-1)))];
    const roleTitle = [stock.catalystReason,stock.swapSurvivor && stock.advance+' 换手活口'].filter(Boolean).join(' · ');
    const badges = (role ? '<span class="watch-tag" data-role-label="'+esc(role)+'" title="'+esc(roleTitle)+'">'+esc(role)+'</span>' : '')+
      concepts.slice(0,2).map(name=>'<span class="watch-tag" data-concept>'+esc(name)+'</span>').join('')+
      (concepts.length>2?'<span class="watch-tag" data-concept title="'+esc(concepts.slice(2).join('、'))+'">+'+(concepts.length-2)+'</span>':'');
    const name = esc(stock.name) + ' <span>' + esc(stock.code) + '</span>';
    const stockCell = '<button class="tname" data-stock="' + esc(stock.symbol) + '">' + name + '</button>'+
      (stock.swapSurvivor?'<small class="watch-stock-note">'+esc(stock.advance)+' 换手活口</small>':'')+
      (stock.catalystReason?'<small class="watch-stock-note">'+esc(stock.catalystReason)+'</small>':'');
    const pin = (stock.primaryRole === '手动自选' || (stock.extensionSeat && stock.primaryRole === clusterRole)) ? '' :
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
