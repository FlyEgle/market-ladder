// Loaded on the local monitoring page. Position data is never embedded in the archive.
export function mountHoldings(element, esc, request, frame, openDetail) {
  const $=element, form=$('holding-form'), rows=$('holding-list'), message=$('holding-status');
  let stocks=[], revision=0, signature=null, lastRead=0, editing=false;
  const price=v=>Number.isFinite(v)?v.toFixed(2):'·';
  const rate=(a,b)=>a>0&&b>0?(100*(a/b-1)).toFixed(2)+'%':'·';
  function paint() {
    const live=frame()||{}, quotes=new Map((live.rows||[]).map(r=>[r.symbol,r.quote]));
    const markup=stocks.map(h=>{
      const q=quotes.get(h.symbol), use=q?.price>0&&(!h.quoteDay||live.day>h.quoteDay);
      const last=use?q.price:h.lastClose, avg=use?q.vwap:null;
      const date=use?live.day:h.quoteDay;
      return '<tr><td><button type="button" class="seat-link" data-holding-stock="'+esc(h.symbol)+'">'+esc(h.name)+'</button> '+esc(h.code)+'</td><td>'+price(last)+'<small>'+esc(date||'等待报价')+
        (date?(use?' 分时':' 收盘'):'')+'</small></td><td>'+rate(last,h.cost)+'</td><td>'+rate(last,h.stopLoss)+
        '</td><td>'+(avg>0?(last>=avg?'均价上方':'均价下方'):'·')+'</td><td><button type="button" class="reset action-ghost" data-edit="'+
        esc(h.code)+'">编辑</button> <button type="button" class="reset action-ghost" data-remove="'+esc(h.code)+'">已清仓移除</button></td></tr>';
    }).join('');
    if(markup!==signature) {
      rows.innerHTML=markup||'<tr><td colspan="6">尚未设置持仓</td></tr>';
      signature=markup;
    }
    $('holding-count').textContent=stocks.length+' / 12';
  }
  async function sync(body) {
    const id=++revision;
    try {
      const data=await request('/holdings',body,30000);
      if(id!==revision)return;
      stocks=data.stocks;lastRead=Date.now();paint();
      message.textContent=body?(body.action==='remove'?'已移除持仓':'已保存持仓'):'';
      if(body?.action==='save')form.reset();
    } catch(error){if(id===revision)message.textContent=error.message;}
  }
  form.onsubmit=async e=>{
    e.preventDefault();if(editing)return;editing=true;
    const number=id=>$(id).value===''?null:Number($(id).value);
    try{await sync({action:'save',code:$('holding-code').value.trim(),cost:number('holding-cost'),
      stop_loss:number('holding-stop'),note:$('holding-note').value});}finally{editing=false;}
  };
  rows.onclick=async e=>{
    const b=e.target.closest('[data-remove],[data-edit],[data-holding-stock]');if(!b||editing)return;
    if(b.dataset.holdingStock){
      const h=stocks.find(item=>item.symbol===b.dataset.holdingStock);
      if(h) openDetail({symbol:h.symbol, code:h.code, name:h.name});
      return;
    }
    if(b.dataset.edit){
      const h=stocks.find(x=>x.code===b.dataset.edit);if(!h)return;
      for(const [id,v] of [['code',h.code],['cost',h.cost],['stop',h.stopLoss],['note',h.note]])$('holding-'+id).value=v??'';
      $('holding-cost').focus();return;
    }
    editing=true;
    try{await sync({action:'remove',code:b.dataset.remove});}finally{editing=false;}
  };
  function refresh(force=false){
    paint();
    if(!editing&&(force||Date.now()-lastRead>=60000)){lastRead=Date.now();return sync();}
  }
  return refresh;
}
