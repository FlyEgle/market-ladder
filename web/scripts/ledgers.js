// This module is requested only when a private ledger opens on the local service.
const ledgers=new Map();
const directions={up:'看涨 / 跑赢',down:'看跌 / 跑输',flat:'持平'};
const scopes={market:'大盘',sector:'板块超额',stock:'个股'};
const authors={user:'个人',ai:'AI'};
const confidence={high:'高',medium:'中',low:'低'};
const verdict={avoided:'规避回撤',opportunity:'机会成本',neutral:'中性',pending:'待到期',unknown:'行情不足',hit:'命中',miss:'未命中'};
const pct=n=>Number.isFinite(n)?n.toLocaleString('zh-CN',{maximumFractionDigits:2,minimumFractionDigits:2})+'%':'·';
const quoted=n=>Number.isFinite(n)?String(n):'·';
const options=(choices,esc)=>Object.entries(choices).map(([k,v])=>'<option value="'+esc(k)+'">'+esc(v)+'</option>').join('');
const cell=(value)=>'<td>'+value+'</td>';
const today=()=>new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());
const groups=(header,rows,empty)=>'<div class="ledger-scroll"><table><thead><tr>'+header.map(text=>'<th scope="col">'+text+'</th>').join('')+
  '</tr></thead><tbody>'+(rows.length?rows.map(row=>'<tr>'+row.map(cell).join('')+'</tr>').join(''):
  '<tr><td colspan="'+header.length+'" class="panel-note">'+empty+'</td></tr>')+'</tbody></table></div>';
const remove=(row,esc)=>'<button type="button" class="reset action-ghost" data-delete="'+esc(row.id)+'" aria-label="删除 '+esc(row.name||row.target||'')+' 的记录">删除</button>';
function rate(count,n){return n>0?pct(100*count/n):'·';}
function countNote(n,min){return n>0 && n<min?' <small>样本较少</small>':'';}
function salesTables(data,esc){
  const totals=data.horizons.map(h=>{
    const s=data.summary[h];
    return ['T+'+esc(h),String(s.n)+countNote(s.n,data.minSamples),s.avoided+' · '+rate(s.avoided,s.n),
      s.opportunity+' · '+rate(s.opportunity,s.n),s.neutral,pct(s.meanReturn),s.pending+' / '+s.unknown];
  });
  const records=data.rows.map(row=>{
    const entry=row.basis==='exit_price'?'实际卖价':'卖出日收盘参照';
    const values=data.horizons.map(h=>{
      const r=row.results[h];
      return (Number.isFinite(r.returnPct)?'<b>'+pct(r.returnPct)+'</b> ':'')+esc(verdict[r.status]||r.status)+
        (r.day?'<small>'+esc(r.day)+'</small>':'');
    });
    return [esc(row.day),'<b>'+esc(row.name||row.code)+'</b><small>'+esc(row.code)+'</small>',
      quoted(row.referencePrice)+'<small>'+entry+'</small>',esc(row.exitReason||'·'),...values,remove(row,esc)];
  });
  return '<p class="panel-note">正收益代表卖出后的机会成本，负收益代表避开的回撤。中性带为 ±'+esc(quoted(data.neutralBandPct))+'%。</p>'+
    groups(['交易日后','已结算 n','规避回撤','机会成本','中性','平均后续涨跌','待到期 / 缺档'],totals,'暂无可比周期')+
    '<h3>卖出记录</h3>'+groups(['卖出日','股票','基准价','理由',...data.horizons.map(h=>'T+'+esc(h)),'操作'],records,'尚未登记卖出记录');
}
function judgmentTables(data,esc){
  const totals=Object.entries(data.summary).map(([author,s])=>[esc(authors[author]||author),s.n+countNote(s.n,data.minSamples),
    pct(s.hitRate),s.hit,s.miss,s.neutral,String(s.backfilledN),pct(s.sameDayHitRate)+'<small>n = '+esc(s.sameDayN)+'</small>']);
  const sectors=new Map(data.sectorTargets.map(row=>[row.key,row.name]));
  const records=data.rows.map(row=>{
    const r=row.result;
    const target=row.scope==='sector'?(sectors.get(row.target)||row.target):row.target;
    const unit=row.scope==='sector'?' 个百分点':'%';
    const result=r.status==='unknown'?'未核验':verdict[r.status]||r.status;
    const evidence='<b>'+esc(result)+'</b>'+(Number.isFinite(r.changePct)?' · '+r.changePct.toFixed(2)+unit:'')+
      '<small>'+esc([r.endDay,r.reason].filter(Boolean).join(' · '))+'</small>';
    const criterion=row.criteria?'自定义 · '+row.criteria:'按方向核验，中性带 ±'+row.band_pct+unit;
    return [esc(row.day)+(row.backfilled?'<small>事后补录</small>':''),esc(authors[row.author]),esc(scopes[row.scope])+'<small>'+esc(target)+'</small>',
      esc(directions[row.direction])+'<small>置信度 '+esc(confidence[row.confidence])+'</small>','T+'+esc(row.timeframe_days),evidence,
      '<details><summary>查看依据</summary>'+esc(criterion)+(row.reasoning?'<p>'+esc(row.reasoning)+'</p>':'')+'</details>',remove(row,esc)];
  });
  return '<p class="panel-note">命中率以已结算记录为分母，含中性样本。待到期、缺档和未经核验的自定义判断单列。</p>'+
    groups(['作者','已结算 n','命中率','命中','未命中','中性','其中补录','当日登记命中率'],totals,'暂无已结算判断')+
    '<h3>判断记录</h3>'+groups(['判断日','作者','范围 / 目标','方向','观察期','结算结果','核验与推理','操作'],records,'尚未登记盘后判断');
}
function saleForm(){
  return '<label>卖出日<input required type="date" name="day"></label>'+
    '<label>股票代码<input required name="code" pattern="[0-9]{6}" maxlength="6" inputmode="numeric" placeholder="6 位代码"></label>'+
    '<label>实际卖出价<input type="number" step="any" min="0" name="exit_price" placeholder="未填用当日收盘价"></label>'+
    '<label>卖出理由<input name="exit_reason" placeholder="选填"></label><button class="reset action-primary">登记卖出</button>';
}
function judgmentForm(data,esc){
  return '<label>判断日<input required type="date" name="day"></label>'+
    '<label>作者<select name="author">'+options(authors,esc)+'</select></label>'+
    '<label>范围<select name="scope">'+options(scopes,esc)+'</select></label>'+
    '<label>目标<input required name="target" list="judgment-targets"><datalist id="judgment-targets"></datalist></label>'+
    '<label>方向<select name="direction">'+options(directions,esc)+'</select></label>'+
    '<label>置信度<select name="confidence">'+options(confidence,esc)+'</select></label>'+
    '<label>观察交易日<input required inputmode="numeric" name="timeframe_days" list="judgment-timeframes" pattern="[1-9][0-9]*" placeholder="任意正整数"></label>'+
    '<datalist id="judgment-timeframes">'+data.timeframes.map(n=>'<option value="'+esc(n)+'"></option>').join('')+'</datalist>'+
    '<label><span id="judgment-band-unit">中性带（±%）</span><input required name="band_pct" type="number" min="0" step="any" value="'+esc(data.bandPct)+'"></label>'+
    '<label>可验证标准<select name="rule"><option value="direction">方向与中性带，自动结算</option><option value="text">自定义文字，留待人工核验</option></select></label>'+
    '<label hidden id="judgment-rule-text">自定义标准<input name="criteria" placeholder="写下如何核验"></label>'+
    '<label>推理说明<input name="reasoning" placeholder="选填"></label>'+
    '<button class="reset action-primary">登记判断</button>';
}

function createLedger(resource,$,esc,request){
  const sale=resource==='trade-outcomes';
  const host=$(resource+'-content'), route='/'+resource;
  let mounted=false, busy=false, version=0, current, intent=null;
  function form(){return $(resource+'-form');}
  function el(name){return form().elements.namedItem(name);}
  function message(text){$(resource+'-note').textContent=text;}
  function syncFields(){
    if(sale)return;
    const scope=el('scope').value,target=el('target');
    const focusedScope=target.dataset.scope;
    if(scope!==focusedScope){
      target.value=scope==='market'?current.marketTarget:'';
      target.readOnly=scope==='market';target.dataset.scope=scope;
      target.placeholder=scope==='sector'?'搜索名称并选择板块':'6 位股票代码';
      $('judgment-targets').innerHTML=scope==='sector'?current.sectorTargets.map(t=>
        '<option value="'+esc(t.key)+'">'+esc(t.name)+'</option>').join(''):'';
      $('judgment-band-unit').textContent=scope==='sector'?'中性带（±百分点）':'中性带（±%）';
    }
    const custom=el('rule').value==='text';
    $('judgment-rule-text').hidden=!custom;
    el('criteria').required=custom;
  }
  function render(data){
    current=data;
    if(!mounted){
      host.innerHTML='<form class="ledger-form" id="'+resource+'-form">'+(sale?saleForm():judgmentForm(data,esc))+'</form>'+
        '<div class="ledger-actions"><button type="button" class="reset" id="'+resource+'-refresh">刷新结算</button>'+
        '<span id="'+resource+'-note" class="panel-note" role="status"></span></div><div id="'+resource+'-tables"></div>';
      el('day').value=data.asOf||today();
      if(!sale){
        el('confidence').value='medium';
        el('timeframe_days').value=data.timeframes[0]??'';
        form().onchange=syncFields;
        syncFields();
      }
      form().onsubmit=submit;
      $(resource+'-refresh').onclick=refresh;
      $(resource+'-tables').onclick=removeRecord;
      mounted=true;
    }
    $(resource+'-tables').innerHTML=sale?salesTables(data,esc):judgmentTables(data,esc);
  }
  async function refresh(){
    if(busy)return;
    const seq=++version;
    if(!mounted)host.textContent='正在读取本机复盘记录…';
    try{
      const data=await request(route);
      if(seq===version){render(data);message('');}
    }catch(error){
      if(seq!==version)return;
      if(mounted)message(error.message);
      else {
        host.innerHTML='<p role="status">'+esc(error.message)+'</p><button class="reset" id="'+resource+'-retry">重试读取</button>';
        $(resource+'-retry').onclick=refresh;
      }
    }
  }
  async function submit(event){
    event.preventDefault();if(busy)return;
    const data=Object.fromEntries(new FormData(form()));
    if(sale){
      const key=JSON.stringify(data);
      if(intent?.key!==key)intent={key,id:crypto.randomUUID()};
      data.request_id=intent.id;
      if(data.exit_price==='')delete data.exit_price;
      else data.exit_price=Number(data.exit_price);
    }else{
      if(data.rule!=='text')data.criteria='';
      delete data.rule;
    }
    busy=true;++version;message('正在登记…');
    try{
      render(await request(route,data));
      if(sale){el('code').value='';el('exit_price').value='';el('exit_reason').value='';intent=null;}
      else {el('reasoning').value='';el('criteria').value='';}
      message('已保存至本机。');
    }catch(error){message(error.message);}
    finally{busy=false;}
  }
  async function removeRecord(event){
    const id=event.target.closest('[data-delete]')?.dataset.delete;
    if(!id||busy||!window.confirm('删除这条复盘记录？'))return;
    busy=true;++version;
    try{render(await request(route+'?id='+encodeURIComponent(id),undefined,undefined,'DELETE'));message('记录已删除。');}
    catch(error){message(error.message);}
    finally{busy=false;}
  }
  return refresh;
}
export async function showLedger(resource,$,esc,request){
  if(!ledgers.has(resource))ledgers.set(resource,createLedger(resource,$,esc,request));
  await ledgers.get(resource)();
}
