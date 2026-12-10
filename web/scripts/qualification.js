// Loaded on demand by the online rotation view. All evidence and rules come from the selected archive.
const states = {PASS:'通过', FAIL:'未通过', UNKNOWN:'证据不足'};
const numeric = new Intl.NumberFormat('zh-CN', {maximumFractionDigits:2});
function badge(status) {
  const code = Object.hasOwn(states, status) ? status : 'UNKNOWN';
  return '<span class="qual-status" data-state="'+code+'">'+code+' · '+states[code]+'</span>';
}
function observed(item, esc) {
  if (item.value == null) return '<span class="panel-note">未取得</span>';
  const value = typeof item.value === 'number' ? numeric.format(item.value) : item.value;
  return esc(value)+esc(item.unit || '');
}
function manualLevelForm(card, levels, esc) {
  if (!levels?.length) return '';
  const confirmed = card.confirmedLevel;
  const options = levels.map(level => '<option value="'+esc(level)+'"'+
    (level === confirmed ? ' selected' : '')+'>'+esc(level)+'</option>').join('');
  return '<form class="qual-manual" data-qual-key="'+esc(card.key)+'"><label>人工确认等级 '+
    '<select name="level" required><option value="">请选择</option>'+options+'</select></label>'+
    '<button type="submit" class="reset">确认等级</button>'+
    (confirmed ? '<button type="submit" class="reset action-ghost" value="revoke" formnovalidate>撤销确认</button>' : '')+
    '<small class="panel-note">'+(confirmed ? '已人工确认 '+esc(confirmed) : '尚未人工确认')+'</small></form>';
}
function basketCard(card, levels, esc) {
  const facts = card.items;
  const glance = facts.filter(item=>['maBreadth','maBias','flowStreak'].includes(item.key))
    .map(item=>'<span title="'+esc(item.reason || item.rule)+'">'+esc(item.label)+' <b>'+observed(item, esc)+'</b>'+
      (item.value!=null && item.status==='UNKNOWN'?' <small>待核</small>':'')+'</span>').join('');
  const review = card.downgrade;
  const flag = review ? '<aside class="qual-review"><b>降级复核 · '+esc(review.from)+' → '+esc(review.to)+'</b><p>'+
    review.reasons.map(esc).join('、')+'</p></aside>' : '';
  const steps = card.levels.map(level=>'<span><b>'+esc(level.label)+'</b> '+badge(level.status)+'</span>').join('');
  const rows = facts.map(item=>'<tr><th scope="row">'+esc(item.label)+'</th><td>'+observed(item,esc)+'</td><td>'+badge(item.status)+
    '</td><td>'+esc(item.rule || '')+(item.reason?'<small>'+esc(item.reason)+'</small>':'')+'</td></tr>').join('');
  return '<details class="qual-card" data-basket="'+esc(card.key)+'"><summary><div><strong>'+esc(card.name)+'</strong><span class="qual-level">'+esc(card.level)+'</span>'+
    (review?'<span class="qual-alert">需降级复核</span>':'')+'</div><div class="qual-glance">'+glance+'</div>'+
    '<span class="qual-next">核验 '+esc(card.statusLevel || card.level)+' '+badge(card.status)+'</span></summary>'+
    '<div class="qual-detail"><p class="panel-note">核心成员 '+esc(card.coreCount)+' 只 · 成员版本 '+esc(card.membersVersion)+'</p>'+
    (card.recordedLevel?'<p>'+esc(card.recordedLevelSource || '已记录等级')+' '+esc(card.recordedLevel)+(card.recordedLevelDay?'（'+esc(card.recordedLevelDay)+'）':'')+' · 本日证据支持 '+esc(card.evidenceLevel || card.level)+'</p>':'')+
    flag+'<div class="qual-steps">'+steps+'</div><div class="overflow qual-table" tabindex="0" role="region" aria-label="'+esc(card.name)+'资格核验明细"><table><thead><tr><th>核验项</th><th>实测值</th><th>状态</th><th>规则与依据</th>'+
    '</tr></thead><tbody>'+rows+'</tbody></table></div>'+manualLevelForm(card,levels,esc)+'</div></details>';
}
function showObservation(obs, node, esc) {
  node.hidden = !obs;
  if (!obs) return;
  if (!obs.snapshotId) {
    node.textContent=obs.day+' · 尚无当日盘后观测';
    return;
  }
  const indices = Object.entries(obs.indices || {}).map(([symbol,close]) => esc(symbol)+' '+esc(numeric.format(close)));
  node.innerHTML = '<div><strong>盘后观测</strong> '+esc(obs.day)+' · '+esc(obs.source || '来源待核')+'</div>'+
    '<div>行业资金 '+esc(obs.families)+' 个行业 · 成员资金 '+esc(obs.members)+' / '+esc(obs.memberTarget)+
    ' 只 · 成长指数 '+(indices.join('、') || '待补')+' · 市场阶段 '+esc(obs.cycle || '待补')+
    (typeof obs.marketDown==='boolean' ? '（'+(obs.marketDown?'下行':'非下行')+'）' : '')+'</div>'+
    (obs.warnings?.length ? '<div class="panel-note">'+obs.warnings.map(esc).join(' · ')+'</div>' : '');
}
export function showQualifications(report, $, esc, actions) {
  const search=$('qualification-search'), host=$('qualification-results'), hints=report.exitHints;
  const note = hints ? ' · 双仓止盈参考：核心仓 '+hints.corePct+'%，交易仓 '+hints.tradingPct+'%' : '';
  $('qualification-meta').textContent=report.day+' · 规则 '+report.version+note;
  $('qualification-hints').textContent=[hints?.coreRule,hints?.tradingRule].filter(Boolean).join(' ');
  function render() {
    const opened=new Set([...host.querySelectorAll('details[open]')].map(card=>card.dataset.basket));
    const query=search.value.trim().toLowerCase();
    const cards=report.cards.filter(card=>(card.name+' '+card.key).toLowerCase().includes(query));
    host.innerHTML=cards.length ? cards.map(card=>basketCard(card,report.manualLevels,esc)).join('')
      : '<p class="panel-note">'+(query?'没有匹配的产业篮子。':'该交易日没有已生效的精选产业篮子。')+'</p>';
    host.querySelectorAll('details[data-basket]').forEach(card=>{card.open=opened.has(card.dataset.basket);});
  }
  search.oninput=render;
  render();
  showObservation(report.observation, $('qualification-observation'), esc);
  if (!actions) return;
  const status=$('qualification-action-status'), collect=$('qualification-collect');
  collect.disabled=!report.canCollect;
  collect.title=report.canCollect?'':'仅可在当日收盘归档后采集该日观测。';
  if (!report.canCollect) status.textContent=collect.title;
  let revision=0, saving=false;
  async function collectStatus(start=false, tracking=false) {
    if (!actions.current()) return;
    const seq=++revision;
    if (start) {collect.disabled=true;status.textContent='正在提交采集任务…';}
    try {
      const job=await actions.request('/qualification-collect', start ? {day:report.day} : undefined);
      if (!actions.current() || seq!==revision) return;
      const running=job.state==='running';
      collect.disabled=!report.canCollect || running;
      if (job.day===report.day) status.textContent=job.message || (running?'正在采集盘后观测…':'');
      if (running) {
        setTimeout(()=>collectStatus(false, tracking || start || job.day===report.day), 1500);
      } else if ((start || tracking) && job.day===report.day && job.state==='done') {
        await actions.reload();
      }
    } catch (error) {
      if (!actions.current() || seq!==revision) return;
      status.textContent='采集状态读取失败 · '+error.message;
      collect.disabled=!report.canCollect;
    }
  }
  collect.onclick=()=>collectStatus(true);
  if (report.canCollect) collectStatus();
  host.onsubmit=async event=>{
    const form=event.target.closest('form[data-qual-key]');
    if (!form) return;
    event.preventDefault();
    if (saving || !actions.current()) return;
    const action=event.submitter?.value==='revoke'?'revoke':'confirm', level=form.elements.level.value;
    if (action==='confirm' && !report.manualLevels.includes(level)) return;
    const controls=form.querySelectorAll('button,select');
    saving=true;controls.forEach(control=>{control.disabled=true;});
    try {
      const payload={day:report.day,key:form.dataset.qualKey,action};
      if (action==='confirm') payload.level=level;
      const updated=await actions.request('/qualification-confirm',payload,30000);
      if (!actions.current()) return;
      if (updated.day!==report.day) throw Error('归档日期不一致，请重新核验');
      report=updated;
      render();
      status.textContent=action==='revoke'?'已撤销人工确认。':'已保存人工确认等级。';
    } catch (error) {
      if (actions.current()) status.textContent='等级更新失败 · '+error.message;
    } finally {saving=false;controls.forEach(control=>{control.disabled=false;});}
  };
}
