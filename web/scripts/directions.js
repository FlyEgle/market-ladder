// Shared by the archived watch view and the live custom-cluster editor.
let pendingDirectionDraft = null;

function directionList(host, report, onPrefill) {
  if (!host) return;
  const rows = report?.proposals || [];
  if (report?.status !== 'READY' || !rows.length) {
    host.innerHTML = '';
    const note = document.createElement('p');
    note.className = 'panel-note';
    note.textContent = !report ? '该日归档尚无新主线研究记录。' :
      report.status === 'READY' ? '该日没有达到筛选门槛的未覆盖方向。' : (report.reason || '该日归档数据不足，暂无法判断。');
    host.appendChild(note);
    host.onclick = null;
    return;
  }
  const isExpanded = host.dataset.reportDay === report.day && host.querySelector('details')?.open;
  host.dataset.reportDay = report.day;
  const percent = v => Number.isFinite(v) ? v.toLocaleString('zh-CN', {maximumFractionDigits:2}) + '%' : '·';
  const multiple = v => Number.isFinite(v) ? v.toFixed(2)+'×' : '·';
  function row(proposal, index) {
    const strength = v => v > 0 ? 'up' : v < 0 ? 'down' : '';
    const title = proposal.kind === 'industry' ? cleanIndustry(proposal.name) : proposal.name;
    return '<li class="direction-row"><div><strong>'+esc(title)+'</strong> <small>'+esc(proposal.memberCount)+' 只成分</small>'+
      '<p>涨幅 <b class="'+strength(proposal.change)+'">'+percent(proposal.change)+'</b> · 超额 <b class="'+
      strength(proposal.excess)+'">'+percent(proposal.excess)+'</b> · 量比 '+multiple(proposal.volumeRatio)+
      ' · 涨停 '+esc(proposal.limitCount)+' 只</p><small>前序跑赢 '+esc(proposal.priorPositiveDays)+' / '+
      esc(proposal.historyDays)+' 个可比交易日</small></div>'+
      (onPrefill ? '<button type="button" class="reset action-ghost" data-direction-index="'+index+'">预填产业簇</button>' : '')+'</li>';
  }
  const initial = Number.isInteger(report.previewLimit) ? Math.max(0, report.previewLimit) : rows.length;
  const list = (items, offset) => '<ul class="direction-list">'+items.map((p,i)=>row(p,offset+i)).join('')+'</ul>';
  host.innerHTML = '<p class="panel-note">'+esc(report.day)+' · '+rows.length+' 个合格方向 · 量比以成员历史成交额为基准</p>'+
    list(rows.slice(0,initial),0)+(rows.length > initial ? '<details class="direction-more"'+(isExpanded?' open':'')+
    '><summary>查看其余 '+(rows.length-initial)+' 个方向</summary>'+list(rows.slice(initial),initial)+'</details>':'');
  host.onclick = onPrefill ? event => {
    const button = event.target.closest('[data-direction-index]');
    const proposal = button && rows[Number(button.dataset.directionIndex)];
    if (proposal) onPrefill(proposal, report.day);
  } : null;
}

function showWatchDirections(session) {
  directionList($('watch-directions'), session?.directionDiscovery, served ? (proposal,day) => {
    pendingDirectionDraft = {proposal,day};
    location.hash = '#settings';
  } : null);
}
