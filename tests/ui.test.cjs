const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

class Element {
  constructor(tagName = 'DIV', textContent = '', key = '', children = []) {
    this.tagName = tagName;
    this.textContent = textContent;
    this.value = '';
    this.props = new Map();
    if (key) this.setAttribute('data-live-key', key);
    this.children = [];
    this.listeners = {};
    for (const child of children) this.insertBefore(child, null);
  }

  get dataset() { return {liveKey: this.getAttribute('data-live-key')}; }
  get attributes() { return [...this.props].map(([name, value]) => ({name, value})); }
  get firstElementChild() { return this.children[0] || null; }
  get nextElementSibling() { return this.parent?.children[this.parent.children.indexOf(this) + 1] || null; }
  get childElementCount() { return this.children.length; }
  setAttribute(name, value) { this.props.set(name, String(value)); }
  getAttribute(name) { return this.props.get(name); }
  hasAttribute(name) { return this.props.has(name); }
  removeAttribute(name) { this.props.delete(name); }
  insertBefore(node, cursor) {
    node.remove();
    this.children.splice(cursor ? this.children.indexOf(cursor) : this.children.length, 0, node);
    node.parent = this;
  }
  remove() {
    if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
  cloneNode() {
    const node = new Element(this.tagName, this.textContent, '', this.children.map(child => child.cloneNode()));
    node.props = new Map(this.props);
    return node;
  }
  querySelectorAll() { return []; }
  insertAdjacentHTML() {}
  addEventListener(name, callback) { this.listeners[name] = callback; }
}

function load(...files) {
  const elements = new Map();
  const $ = id => {
    if (id === 'sprite-canvas') return null;
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  $('seat-data').textContent = '{"kinds":{},"rows":[]}';
  const timers = [];
  const silent = () => {};
  const env = {
    $, data:[{date:'2026-12-01'}], esc:String, money:String, price:String, pct:String, value:String,
    market:$('markets'), search:$('search'), sort:$('sort'),
    selected:() => ({}), cleanIndustry:String, metricNumber:String, served:false,
    localStorage:{getItem:silent,setItem:silent}, window:{}, performance, AbortSignal, URLSearchParams, URL,
    location:{reload:silent}, clearTimeout:silent, setTimeout:(call, delay) => { timers.push({call,delay}); },
    document:{documentElement:{dataset:{}},querySelector:$,addEventListener:silent}, ResizeObserver:class {observe(){}},
  };
  const context = vm.createContext(env);
  const run = code => vm.runInContext(code, context);
  for (const file of files) run(fs.readFileSync(path.join(__dirname,'..','web','scripts',file),'utf8'));
  return {run, $, timers, env};
}

test('live tape reorders existing button nodes and updates their active children in place', () => {
  const {run, env} = load('workbench.js','tape-chart.js');
  const label = new Element('B','旧价格');
  const stock = new Element('BUTTON','','stock',[label]);
  const event = new Element('BUTTON','异动','alert');
  const removed = new Element('BUTTON','','stale');
  env.parent = new Element('DIV','', '', [stock,event,removed]);
  env.next = new Element('DIV','','',[
    new Element('BUTTON','异动','alert'),new Element('BUTTON','','stock',[new Element('B','新价格')]),
  ]);
  run('reconcileTapeChildren(parent,next)');
  assert.deepEqual(env.parent.children,[event,stock]);
  assert.equal(stock.firstElementChild,label);
  assert.equal(label.textContent,'新价格');
});

test('completed archive refresh reloads the 龙虎榜 route after a popup closes', async () => {
  const {run,$,env} = load('workbench.js','tape-chart.js');
  const modal = $('detail');
  let reloads = 0;
  env.location.reload = () => { reloads++; };
  modal.open = true;
  await run(`wb.page='lhb'; refreshView.requested=true; refreshView.state='running';
    workbenchRequest=async()=>({state:'done',day:'2026-12-02',archivedAt:'2026-12-02T17:30:00+08:00'}); checkRefreshStatus()`);
  assert.equal(reloads,0);
  assert.equal(run('refreshView.pending'),true);
  modal.open = false;
  await run('checkRefreshStatus()');
  assert.equal(reloads,1);
});

test('Top 100 opens a listed non-pool stock, and pulse renders eight metrics with semantic tones', () => {
  const {run,$,env} = load('review.js');
  env.session = {seatBoard:[{symbol:'sh600000', name:'示例', code:'600000', lhb:{}}],
    capacity:[{symbol:'sh600000',name:'示例',code:'600000',themes:[],lhb:{listed:true,
      signals:[{style:'retail',label:'散户席位净买'}]}}],
    pulse:{cycle:'存量抱团',change:1,premium:-2,index:{change:-1}}};
  run('renderResearch(session)');
  assert.match($('capacity-rows').innerHTML,/data-stock="sh600000"/);
  assert.match($('capacity-rows').innerHTML,/data-style="retail"/);
  assert.equal(($('pulse-metrics').innerHTML.match(/<strong\b/g)||[]).length,8);
  assert.match($('pulse-metrics').innerHTML,/class="up".*class="down"/);
  assert.deepEqual(Array.from(run("['增量主升','存量抱团','退潮防守','待归档'].map(cycleTone)")),
    ['hot','mixed','cold','neutral']);
});

test('detail refresh retries transient errors for two minutes and retains manual trigger', async () => {
  const {run,$,env,timers} = load('stock-dialog.js','stock-chart.js');
  $('detail').open = true;
  assert.equal(typeof $('detail-refresh').listeners.click,'function');
  assert.equal(run('detailRetryDelays.reduce((a,b)=>a+b,0)'),120000);
  env.fetch = async () => { throw Error('transient'); };
  await run("chartState.stock={symbol:'sh600000'}; chartState.day='2026-12-02'; updateStockDetail(chartState.stock,chartState.day)");
  assert.equal($('detail-refresh-status').textContent,'详情补档中');
  assert.equal(timers.shift().delay,5000);
  env.fetch = async () => ({ok:true,json:async () => ({adjustment:'2',day:[['2026-12-02']],intraday:[['1030']]})});
  await run('showMarketChart=()=>{}; showFeed=()=>{}; updateStockDetail(chartState.stock,chartState.day,1)');
  assert.equal($('detail-refresh-status').textContent,'');
  assert.equal(timers.length,0);
});

test('stock canvas uses theme variables for volume, price, limit and moving average lines', () => {
  const {run,$,env} = load('stock-dialog.js','stock-chart.js');
  $('detail').open=true;
  const styles=[];
  const drawing = new Proxy({}, {
    get:() => () => {},
    set:(_, key, value) => { if (key.endsWith('Style')) styles.push(value); return true; },
  });
  $('stock-chart').getContext=()=>drawing;
  $('stock-chart').getBoundingClientRect=()=>({width:460,height:282});
  env.getComputedStyle=()=>({getPropertyValue:name=>name});
  run(`chartState.stock={upper:11}; chartState.data={
    intraday:[['0931',10.8,10.7,3000],['0932',10.7,10.7,2000]],
    day:Array.from({length:65},()=>['2026-12-02',10.1,11,10,10.8,3000])
  }; paintMarketChart()`);
  for (const variable of ['--chart-volume-up','--chart-volume-down','--tape-price','--chart-limit']) assert.ok(styles.includes(variable));
  run("chartState.period='day'; paintMarketChart()");
  assert.ok(styles.includes('--ma-60'));
});

test('Web Audio ignores the initial archive and repeated events', () => {
  const {run,env} = load('workbench.js','tape-chart.js');
  const noop = () => {};
  let notes = 0;
  const when = Date.now()/1000-2;
  env.audio = {state:'running',currentTime:0,destination:{}, createOscillator:() => ({
    frequency:{},connect:() => ({connect:noop}),start:() => {notes++;},stop:noop}),
    createGain:() => ({gain:{setValueAtTime:noop,linearRampToValueAtTime:noop,exponentialRampToValueAtTime:noop}})};
  env.first = {day:'one',events:[{time:when-1,symbol:'a',kind:'半路点火'}]};
  env.second = {day:'one',events:[{time:when,symbol:'a',kind:'板块集体异动'},...env.first.events]};
  run('tapeSound.enabled=true; tapeSound.context=audio; playTapeEvents(first)');
  assert.equal(notes,0);
  run('playTapeEvents(second); playTapeEvents(second)');
  assert.equal(notes,1);
});

test('catalyst cards keep dual roles, risk status and validated source links', () => {
  const {run, env} = load('catalyst.js');
  env.sample = {
    symbol:'sh600000', name:'样本股', role:'盘前催化', covered:true, runupRisk:true,
    core:'容量中军', typical:300000000, limitUps60:3, limitSamples:59,
    popularity:{name:'同花顺热股榜',rank:18,stamp:'2026-12-03T09:05:00+08:00'},
    decision:{state:'doubt',mode:'风向标观察',reason:'近 5 日涨幅超过 15%'},
    auctionPlan:{gapMin:2,gapMax:7,effectiveCash:24000000},
    auction:{status:'sealed',label:'催化风向标',price:11,ratio:.1},
    events:[{source:'cninfo',url:'https://static.cninfo.com.cn/notice.pdf',title:'合同',precision:'date',
      published:'2026-12-03',seen:'2026-12-03T08:54:20+08:00',proof:{kind:'重大合同',note:'依据'}}],
  };
  const html = run('catalystRow(sample)');
  assert.match(html,/技术 \+ 催化/);
  assert.match(html,/潜伏盘兑现风险/);
  assert.match(html,/data-catalyst-detail="sh600000"/);
  assert.match(run('catalystRow(sample,true)'),/加入盯盘/);
  assert.match(run('catalystRow({...sample,inWatch:true},true)'),/已入池/);
  assert.match(run('catalystRow({...sample,auction:null},false,true)'),/竞价未实时采样/);
  assert.match(fs.readFileSync(path.join(__dirname,'..','web','styles','panels.css'),'utf8'),/data-decision="abandon"\] \{color:var\(--quiet\)\}/);

  assert.match(html,/data-tone="sealed"/);
  assert.match(html,/static.cninfo.com.cn/);
  assert.match(html,/仅日期/);
  assert.match(html,/data-decision="doubt"/);
  assert.match(html,/近 60 日收盘涨停 3 次/);
  assert.match(html,/第 18 名/);
  assert.match(html,/高开 2%–7%/);
  assert.match(html,/风向标观察/);
  assert.match(html,/首见.*08:54:20/);
  assert.equal(run('catalystLink("javascript:alert(1)")'),'');
  assert.equal(run('catalystLink("https://static.cninfo.com.cn.example.com/a")'),'');
  env.sample.risk = {url:'https://static.cninfo.com.cn/risk.pdf',title:'取消中标'};
  assert.match(run('catalystRow(sample)'),/正式风险公告/);
});

test('intraday amount ceiling ignores opening and closing auction spikes', () => {
  const {run} = load('stock-dialog.js','stock-chart.js');
  assert.equal(run("chartAmountCeiling([['0930',0,0,1000],['0940',0,0,70],['1500',0,0,1500]],true)"),70);
  assert.equal(run("chartAmountCeiling([['0930',0,0,1000]],true)"),1000);
  assert.equal(run("chartAmountCeiling([['2026-12-02',0,0,0,0,900]],false)"),900);
});

test('the unclosed minute grows at the same right-edge slot without duplicating a column', () => {
  const {run} = load('workbench.js','tape-chart.js');
  const values=run(`(()=> {
    const minute=[[600,10,null,50],[601,10.2,null,200]];
    const rows=[[600,{last:10,amount:50}],[601,{last:10.2,amount:200}]];
    return [100,160].map(amount=>tapeVolumes(rows,minute,{slot:601,amount,price:10.2},n=>n,10)
      .map(row=>[row.time,row.value]));
  })()`);
  assert.equal(JSON.stringify(values),'[[[600,50],[601,100]],[[600,50],[601,160]]]');
});

test('intraday markers use the same right-labelled minute as prices, volume and index', () => {
  const {run} = load('workbench.js','tape-chart.js');
  const at = time => Date.parse('2026-12-03T' + time + '+08:00') / 1000;
  const slot = time => run('toSlot(' + at(time) + ')');
  assert.equal(slot('10:05:23'),606);
  assert.equal(slot('10:06:00'),607);
  assert.equal(slot('13:00:03'),781);
  assert.equal(slot('11:30:00'),690);
  assert.equal(slot('14:55:00'),895);
});

test('ladder global view shows all stocks and preserves compact filters and detail links', () => {
  const {run,$,env} = load('overview.js');
  const toggle = $('ladder-toggle'), panel = $('ladder'), list = $('ladder-list');
  Object.defineProperty(panel, 'dataset', {value:{}});
  const stocks = Array.from({length:12}, (_,i) => ({
    symbol:'sh6000' + String(i).padStart(2,'0'), code:'6000' + String(i).padStart(2,'0'),
    name:'示例'+i, streak:i===11 ? 3 : 1, groups:i===11 ? ['concept:乙'] : ['concept:甲'],
    amount:1500, onePrice:false, firstSeal:'09:45', openTimes:0,
  }));
  env.state = {group:'concept:甲',level:1,ladderGlobal:false};
  env.expanded = new Set();
  env.levelName = String;
  env.selected = () => ({date:'2026-12-03', stocks,groups:[]});
  let opened;
  env.openStockDetail = stock => { opened = stock.symbol; };
  const visible = () => (list.innerHTML.match(/data-stock=/g) || []).length;

  run('renderLadder(selected())');
  assert.equal(visible(),9);
  assert.match(list.innerHTML,/查看全部 11 只/);
  assert.equal(toggle.getAttribute('aria-expanded'),'false');
  toggle.listeners.click();
  assert.equal(visible(),12);
  assert.equal(panel.dataset.full,'true');
  assert.equal(toggle.getAttribute('aria-expanded'),'true');
  assert.match($('ladder-note').textContent,/全市场 · 2 个梯队 · 12 只/);
  assert.doesNotMatch(list.innerHTML,/data-reveal/);
  assert.ok(list.innerHTML.indexOf('示例11') < list.innerHTML.indexOf('示例0'));
  const stockButton = {dataset:{stock:stocks[11].symbol},closest:() => null};
  $('main').listeners.click({target:{closest:() => stockButton}});
  assert.equal(opened,stocks[11].symbol);

  toggle.listeners.click();
  assert.equal(visible(),9);
  assert.equal(env.state.group,'concept:甲');
  assert.equal(env.state.level,1);
  assert.equal($('clear-ladder').hidden,false);
});

test('same-day provisional archive reloads the observation pool by captured timestamp', async () => {
  const {run,env,timers} = load('workbench.js','tape-chart.js');
  env.data[0].captured='2026-12-01T15:16:00+08:00';
  let reloads=0;
  env.location.reload=()=>{ reloads++; };
  await run("wb.page='watch'; workbenchRequest=async()=>({state:'provisional',day:'2026-12-01',archivedAt:data[0].captured}); checkRefreshStatus()");
  assert.equal(reloads,0);
  assert.equal(timers.at(-1).delay,15000);
  await run("workbenchRequest=async()=>({state:'provisional',day:'2026-12-01',archivedAt:'2026-12-01T16:36:00+08:00'}); checkRefreshStatus()");
  assert.equal(reloads,1);
});

test('manual lock contention keeps the user waiting and reloads only after a newer archive', async () => {
  const {run,$,env,timers}=load('workbench.js','tape-chart.js');
  env.data[0].captured='original';
  let reloads=0;
  env.location.reload=()=>{ reloads++; };
  await run("wb.page='watch'; workbenchRequest=async()=>({state:'running',day:'2026-12-01'}); checkRefreshStatus()");
  await run("refreshView.requested=true; workbenchRequest=async()=>({state:'deferred',error:'已有归档任务运行',archivedAt:'original',nextRetry:'2026-12-01T17:00:00+08:00'}); checkRefreshStatus()");
  assert.equal(run('refreshView.requested'),true);
  assert.equal(timers.at(-1).delay,1500);
  assert.match($('refresh-message').textContent,/完成后自动更新页面/);
  assert.equal($('refresh-retry').textContent,'');
  assert.equal(reloads,0);
  await run("workbenchRequest=async()=>({state:'provisional',archivedAt:'new'}); checkRefreshStatus()");
  assert.equal(reloads,1);
});

test('龙虎榜 market, evidence and text filters compose and reset; missing amounts sort last', () => {
  const {run,$,env}=load('review.js');
  const stock=(code,name,market,net,checked,reason,amount)=>({code,symbol:(code.startsWith('6')?'sh':'sz')+code,
    name,market,net,lhb:{seatChecked:checked,reports:[{reason,amount}]}});
  env.session={seatBoard:[
    stock('600000','浦发','沪市主板',null,true,'涨幅偏离',1),
    stock('600001','示例甲','沪市主板',-8,false,'三日偏离',5),
    stock('300002','示例乙','创业板',15,true,'换手率',10),
    stock('600003','示例丙','沪市主板',3,false,'三日偏离',6),
  ],issues:[{label:'龙虎榜仍在分批披露，待补齐'}]};
  env.selected=()=>env.session;
  $('lhb-sort').value='sell';
  run('renderSeatBoard(session)');
  assert.ok($('seat-board-rows').innerHTML.indexOf('示例甲') < $('seat-board-rows').innerHTML.indexOf('示例乙'));
  assert.ok($('seat-board-rows').innerHTML.indexOf('浦发') > $('seat-board-rows').innerHTML.indexOf('示例乙'));
  $('lhb-market').value='沪市主板';
  $('lhb-verified').value='no';
  $('lhb-flow').value='sell';
  $('lhb-search').value='三日';
  $('lhb-search').listeners.input();
  assert.match($('lhb-count').textContent,/1 \/ 4/);
  assert.match($('seat-board-rows').innerHTML,/示例甲/);
  assert.match($('seat-board-note').textContent,/2\/4.*待补齐/);
  $('lhb-clear').listeners.click();
  assert.match($('lhb-count').textContent,/4 \/ 4/);
});

test('观察池 text search and turnover sort preserve pinned stocks', () => {
  const {run,$,env}=load('watch.js','review.js');
  const stock=(code,name,turnover,pinned=false)=>({code,symbol:'sz'+code,name,turnover,pinned,tags:[]});
  env.pool={sectors:[],stocks:[stock('000001','测试甲',2,true),stock('000002','测试乙',8),stock('000003','测试丙',5)]};
  env.selected=()=>({observation:env.pool});
  $('watch-sort').value='turnover';
  run('renderWatchRows(pool)');
  assert.ok($('watch-rows').innerHTML.indexOf('测试甲') < $('watch-rows').innerHTML.indexOf('测试乙'));
  assert.ok($('watch-rows').innerHTML.indexOf('测试乙') < $('watch-rows').innerHTML.indexOf('测试丙'));
  $('watch-search').value='000003';
  $('watch-search').listeners.input();
  assert.match($('watch-count').textContent,/1 \/ 3/);
  assert.match($('watch-rows').innerHTML,/测试丙/);
  assert.doesNotMatch($('watch-rows').innerHTML,/测试甲/);
});
