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

test('radar renders a Shanghai timestamp and links event stocks; expired polls cannot overwrite a switched tab', async () => {
  const {run,$,env,timers}=load('limit-radar.js');
  run("renderLimitEvents([{stamp:Date.parse('2026-12-04T09:30:02+08:00')/1000,symbol:'sh600001',name:'测试',kind:'触板',source:'回放'}])");
  assert.match($('limit-events').innerHTML,/09:30:02/);
  assert.match($('limit-events').innerHTML,/data-radar-stock="sh600001"/);
  let finish;
  env.workbenchRequest=()=>new Promise(resolve=>{finish=resolve});
  env.liveLimits=null;
  const waiting=run('pollLimitRadar(radarView.generation)');
  run('++radarView.generation');
  finish({ready:true,updated:123});
  await waiting;
  assert.equal(env.liveLimits,null);
  assert.equal(timers.length,0);
});

test('radar highlights the relevant sentiment cards and clears warnings on recovery', () => {
  const {run,$,env}=load('overview.js','limit-radar.js');
  env.frame={ready:true,status:'盘中采集',coverage:{},metrics:{premium:-1,blowRate:.41}};
  run('renderLimitMetrics(frame); renderLimitPanel(frame,true)');
  const cards=$('kpis').innerHTML;
  assert.equal((cards.match(/<article/g)||[]).length,5);
  assert.match(cards,/炸板率 <span class="limit-warning">分歧拐点/);
  assert.match(cards,/昨涨停溢价 <span class="limit-warning">情绪退潮<\/span><\/h2><strong class="down">/);
  assert.match($('limit-sentiment').textContent,/分歧拐点.*情绪退潮/);
  env.frame.metrics={premium:1,blowRate:.4};
  run('renderLimitMetrics(frame); renderLimitPanel(frame,true)');
  assert.match($('kpis').innerHTML,/昨涨停溢价<\/h2><strong class="up">/);
  assert.equal($('limit-sentiment').hidden,true);
  env.frame.metrics={premium:null,blowRate:null};
  run('renderLimitMetrics(frame)');
  assert.doesNotMatch($('kpis').innerHTML,/limit-warning|class="up"|class="down"/);
});

test('radar slows closed reports at the Shanghai cutoff and refreshes newly archived strengths', async () => {
  const {run,env,timers}=load('limit-radar.js');
  const closed={date:'2026-12-04',closePools:{sealed:true}};
  env.closed=closed;
  assert.equal(run("limitPollDelay(closed,Date.parse('2026-12-04T07:04:59Z'))"),3000);
  assert.equal(run("limitPollDelay(closed,Date.parse('2026-12-04T07:05:00Z'))"),30000);
  assert.equal(run("limitPollDelay({date:closed.date,closePools:{sealed:false}},Date.parse('2026-12-04T07:05:00Z'))"),3000);
  let redraws=0;
  env.overview=()=>{};
  env.renderFilters=()=>redraws++;
  env.liveLimits={...closed,ready:true,updated:123,status:'盘后补录',metrics:{},coverage:{}};
  env.workbenchRequest=async()=>({...env.liveLimits,groupQuoteArchive:'new'});
  await run('pollLimitRadar(radarView.generation)');
  assert.equal(redraws,1);
  assert.equal(timers.at(-1).delay,30000);
});

test('five KPI columns belong to the live overview and event sources stay together', () => {
  const {run,$,env}=load('limit-radar.js');
  Object.assign(env,{state:{limitLive:true},liveLimits:null,clearInterval:()=>{},overview:()=>{},
    renderResearch:()=>{},renderFilters:()=>{}});
  run("pollLimitRadar=()=>{}; syncLimitRadar('review')");
  assert.equal($('kpis').getAttribute('data-columns'),'5');
  assert.equal($('review-panels').firstElementChild,$('limit-panel'));
  run("state.limitLive=false; syncLimitRadar('review')");
  assert.equal($('kpis').hasAttribute('data-columns'),false);
  assert.equal($('review-panels').firstElementChild,$('review-rankings'));
  const css=fs.readFileSync(path.join(__dirname,'..','web','styles','panels.css'),'utf8');
  assert.match(css,/\.kpis\[data-columns="5"\]\s*\{grid-template-columns:repeat\(5,/);
  assert.match(css,/#limit-events small\s*\{white-space:nowrap/);
});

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
    pulse:{cycle:'存量抱团',change:1,premium:-2,limitUp:31,limitDown:18,index:{change:-1}}};
  run('renderResearch(session)');
  assert.match($('capacity-rows').innerHTML,/data-stock="sh600000"/);
  assert.match($('capacity-rows').innerHTML,/data-style="retail"/);
  assert.equal(($('pulse-metrics').innerHTML.match(/<strong\b/g)||[]).length,8);
  assert.match($('pulse-metrics').innerHTML,/<b class="up">31<\/b>.*?<b class="down">18<\/b>/);
  assert.equal($('pulse-index-text').className,'down');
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

test('catalyst empty states distinguish late start, next scan, empty results and missing sources', () => {
  const {run} = load('catalyst.js');
  assert.match(run(`catalystEmpty({lock:{state:'missed'}})`),/09:20 前无有效采集记录/);
  assert.match(run(`catalystEmpty({autoScan:true})`),/尚未采集/);
  assert.match(run(`catalystEmpty({collection:{state:'ok'}})`),/采集已完成/);
  assert.match(run(`catalystEmpty({collection:{state:'partial'}})`),/采集有缺口/);
  assert.match(run(`catalystEmpty({collection:{state:'error'}})`),/采集未完成/);
});

test('catalyst update view reads the archive and reports completion', async () => {
  const {run, $, env} = load('workbench.js','tape-chart.js','catalyst.js');
  env.served = true;
  env.kpi = () => '';
  const routes=[];
  let resolve;
  env.fetch = (route, options) => {
    routes.push([route,options.method]);
    return new Promise(done=>{resolve=done;});
  };
  const payload={day:'2026-12-03',dates:[],upcomingDay:'2026-12-04',autoScan:true,
    nextScan:{phase:'evening',at:'2026-12-03T21:30:00+08:00',day:'2026-12-04'},
    rows:[],scans:[],overseas:[],lock:{state:'missed'},metrics:{}};
  run("wb.page='catalyst'; paintRefresh({state:'running'});");
  const pending=$('catalyst-reload').listeners.click();
  assert.match($('catalyst-update-status').textContent,/正在读取/);
  assert.equal($('workbench-refresh').hidden,true);
  assert.equal($('catalyst-reload').disabled,true);
  await $('catalyst-reload').listeners.click();
  assert.deepEqual(routes,[['/catalyst',undefined]]);
  resolve({ok:true,json:async()=>payload});
  await pending;
  assert.match($('catalyst-update-status').textContent,/已读取本地归档/);
  assert.match($('catalyst-status').textContent,/21:30.*2026-12-04/);
  assert.match($('catalyst-day').innerHTML,/2026-12-04/);
  assert.equal($('catalyst-reload').disabled,false);
});

test('catalyst has one scan action, polls, and displays the next-session draft', async () => {
  const {run, $, env, timers}=load('catalyst.js','workbench.js','tape-chart.js');
  env.served=true;
  env.kpi=()=>'';
  const requests=[], initial={day:'2026-12-03',dates:[],rows:[],scans:[],overseas:[],metrics:{},scanAccess:{allowed:true}};
  const running={state:'running'};
  const done={state:'ok',targetDay:'2026-12-04',count:1};
  let report={...initial,scanJob:running};
  env.fetch=async (route,options)=>{
    requests.push([route,options.method]);
    return {ok:true,json:async()=>options.method==='POST'?running:report};
  };
  run("wb.page='catalyst'; paintRefreshButton('idle'); catalystView.day='2026-12-02';");
  assert.equal($('workbench-refresh').hidden,true);
  await $('workbench-refresh').listeners.click();
  assert.equal(requests.length,0);
  await $('catalyst-scan').listeners.click();
  assert.deepEqual(requests,[['/catalyst-scan','POST'],['/catalyst',undefined]]);
  assert.match($('catalyst-status').textContent,/正在扫描巨潮公告与财联社/);
  assert.equal($('catalyst-scan').disabled,true);
  assert.equal(timers.at(-1).delay,1500);
  report={...initial,day:'2026-12-04',scanJob:done};
  await timers.at(-1).call();
  assert.match($('catalyst-status').textContent,/2026-12-04.*扫描完成.*1 只候选/);
  assert.equal($('catalyst-day').value,'2026-12-04');
  assert.equal($('catalyst-scan').disabled,false);
  report={...initial,scanAccess:{allowed:false,reason:'15:15 收盘后可扫描下一交易日'}};
  await run('loadCatalyst()');
  assert.equal($('catalyst-scan').disabled,true);
  assert.equal($('workbench-refresh').hidden,true);
  assert.match($('catalyst-status').textContent,/15:15 收盘后/);
  const prior=requests.length;
  await $('catalyst-scan').listeners.click();
  assert.equal(requests.length,prior);
});

test('iFinD research leads show source and uncertainty and hide unsafe links', () => {
  const {run,$,env}=load('catalyst.js');
  env.report={ifindConnected:true,ifind:{stamp:'2026-12-03T22:00:00+08:00',rows:[
    {title:'热点样本',source:'财闻',url:'https://example.com/article',seen:'2026-12-03T22:00:00+08:00'},
    {title:'异常链接',source:'媒体',url:'javascript:alert(1)',seen:'2026-12-03T22:00:00+08:00'}]}};
  run('paintIfind(report)');
  assert.equal($('ifind-form').hidden,true);
  assert.match($('ifind-rows').innerHTML,/https:\/\/example.com\/article/);
  assert.match($('ifind-rows').innerHTML,/财闻 · 发布待核/);
  assert.doesNotMatch($('ifind-rows').innerHTML,/javascript:/);
  run('paintIfind({ifindConnected:true})');
  assert.equal($('ifind-rows').innerHTML,'');
});

test('iFinD login reminder distinguishes expired authorization, outages and saved credentials', () => {
  const {run,$,env}=load('catalyst.js');
  env.served=true;
  for (const message of ['请重新登录同花顺','暂时无法连接 iFinD']) {
    env.access={message,notice:true,configured:true,canRemember:true,remembered:true};
    run('paintIfindAccess(access)');
    assert.equal($('ifind-alert').hidden,false);
    assert.equal($('ifind-alert-message').textContent,message);
    assert.equal($('ifind-form').hidden,false);
    assert.equal($('ifind-token').required,false);
  }
  run('paintIfindAccess({...access,notice:false})');
  assert.equal($('ifind-alert').hidden,true);
});

test('event research renders verified issuer links and clearly labels the original evidence', () => {
  const {run,$,env}=load('catalyst.js');
  env.eventReport={research:[{status:'pending',kind:'控制权进展',title:'央企整合',
    targets:[{symbol:'sz002226',name:'江南化工',role:'直接关联',state:'观察但存疑',note:'托管安排'}],
    evidence:[{title:'公司公告',url:'https://static.cninfo.com.cn/example.pdf',source:'cninfo',
      published:'2026-12-03',precision:'date',seen:'2026-12-03T08:55:00+08:00'}]}]};
  run('paintResearch(eventReport)');
  assert.match($('catalyst-research').innerHTML,/板块与重点事件卡片/);
  assert.match($('catalyst-research').innerHTML,/data-research-stock="sz002226"/);
  assert.match($('catalyst-research').innerHTML,/原文与核验依据/);
  assert.match($('catalyst-research').innerHTML,/发布 2026-12-03（仅日期）/);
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
  assert.match(html,/60 日涨停 3 次/);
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

test('closed and developing tape bars use the current chart palette for their direction', () => {
  const {run} = load('workbench.js','tape-chart.js');
  const colors = run(`tapeVolumes([[600,{last:11,amount:50}]], [[600,11]], {slot:601,price:10,amount:80},
    slot=>slot,10,{volumeUp:'rise',volumeDown:'fall'}).map(bar=>bar.color)`);
  assert.deepEqual([...colors],['rise','fall']);
});

test('the unclosed minute grows at the same right-edge slot without duplicating a column', () => {
  const {run} = load('workbench.js','tape-chart.js');
  const values=run(`(()=> {
    const minute=[[600,10,null,50],[601,10.2,null,200]];
    const rows=[[600,{last:10,amount:50}],[601,{last:10.2,amount:200}]];
    return [100,160].map(amount=>tapeVolumes(rows,minute,{slot:601,amount,price:10.2},n=>n,10,{volumeUp:'up',volumeDown:'down'})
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

test('catalyst renders the pool before risk and audit and labels both responsive end cells', () => {
  const template=fs.readFileSync(path.join(__dirname,'..','web','templates','index.html'),'utf8');
  const order=['catalyst-overseas','catalyst-rows','catalyst-research','catalyst-risks','catalyst-metrics','catalyst-rejections','ifind-rows']
    .map(id=>template.indexOf('id="'+id+'"'));
  assert.ok(order.every((position,index)=>position>=0 && (!index || position>order[index-1])));
  const {run,env,$}=load('catalyst.js','workbench.js','tape-chart.js');
  env.row={name:'弹性样本',symbol:'sh688090',bigDays60:3,limitUps60:0,resonance:['半导体'],events:[]};
  const html=run('catalystRow(row,true)');
  assert.match(html,/≥10% 大阳 3 次/);
  assert.match(html,/主线共振/);
  assert.match(html,/data-label="收盘 \/ 次日溢价"/);
  assert.match(html,/data-label="盯盘".*加入盯盘/);
  run('paintIfind({ifind:{rows:[{title:"关联新闻"},{title:"原始线索"}]},research:[{evidence:[{source:"ifind",title:"关联新闻"}]}]})');
  assert.doesNotMatch($('ifind-rows').innerHTML,/关联新闻/);
  assert.match($('ifind-rows').innerHTML,/原始线索/);
});

test('watch add resolves exact names and requires a choice for partial matches', async () => {
  const {run, $, env} = load('watch.js');
  env.selected = () => ({observation:{targetDate:'2026-12-04'}});
  const input=$('watch-add-code'), status=$('watch-adjust-status');
  const matches=[{name:'平安银行',code:'000001',market:'深市主板',exact:false},
    {name:'中国平安',code:'601318',market:'沪市主板',exact:false}];
  const added=[];
  env.workbenchRequest=async route => {
    const q=new URL('http://local'+route).searchParams.get('q');
    return q==='平安银行' ? [{...matches[0],exact:true}] : matches;
  };
  env.added=added;
  run('changeWatch=async (action,code)=>{added.push([action,code]);return true}');
  const submit=()=>$('watch-adjust-form').listeners.submit({preventDefault(){}});
  input.value='平安';
  await submit();
  assert.deepEqual(added,[]);
  assert.match(status.textContent,/请选择匹配/);
  assert.match($('watch-lookup-list').innerHTML,/平安银行.*000001.*中国平安.*601318/);
  input.focus=()=>{};
  $('watch-lookup-list').listeners.click({target:{closest:()=>({dataset:{watchLookup:'601318'}})}});
  await submit();
  input.value='平安银行';
  await submit();
  input.value='０００００１';
  await submit();
  assert.deepEqual(added.map(entry=>Array.from(entry)),[['add','601318'],['add','000001'],['add','000001']]);
});

test('watch popup refresh shows all six archived fields and stops retrying when only intraday is missing', async () => {
  const {run,$,env,timers}=load('stock-dialog.js','stock-chart.js');
  $('detail').open=true;
  env.lhbLabel=entry=>entry?.listed?'上榜 · 席位已核':'—';
  env.AbortSignal={timeout:duration=>{assert.equal(duration,15000); return 'detail-timeout';}};
  env.fetch=async (request, options)=>{
    assert.equal(new URL('http://local'+request).searchParams.get('context'),'watch');
    assert.equal(options.signal,'detail-timeout');
    return {ok:true,json:async()=>({detailDay:'2026-12-02',chartDay:'2026-12-02',
      stock:{industry:'计算机制造',floatCap:1200000000,amount:2e7,turnover:4.5,
      groups:['concept:存储芯片'],lhb:{listed:true}},adjustment:'2',day:[['2026-12-03',10,10,10,10,20e6]],
      week:[['2026-12-03']],year:[['2026-12-03']],announcements:[],news:[]})};
  };
  await run(`showMarketChart=()=>{}; showFeed=()=>{};
    chartState.stock={symbol:'sz301666',code:'301666',name:'大普微-UW'};
    chartState.detailContext='watch'; chartState.day='2026-12-03'; updateStockDetail(chartState.stock,chartState.day)`);
  assert.match($('detail-meta').textContent,/2026-12-02 行情归档/);
  assert.match($('detail-metrics').innerHTML,/4.50%.*20000000.*1200000000.*计算机制造.*存储芯片.*上榜 · 席位已核/);
  assert.match($('detail-groups').textContent,/存储芯片/);
  assert.equal($('detail-refresh-status').textContent,'');
  assert.equal(timers.length,0);
});

test('finished news failure has a distinct source message without a retry timer', async () => {
  const {run,$,env,timers}=load('stock-dialog.js','stock-chart.js');
  $('detail').open=true;
  env.fetch=async()=>({ok:true,json:async()=>({adjustment:'2',day:[['2026-12-03']],announcements:[],
    news:[],sourceStatus:{news:'unavailable',announcements:'ok'}})});
  await run(`showMarketChart=()=>{}; chartState.stock={symbol:'sz000858'};chartState.day='2026-12-03';
    chartState.feed='news';chartState.detailContext='catalyst';updateStockDetail(chartState.stock,chartState.day)`);
  assert.match($('detail-feed').innerHTML,/来源暂不可用/);
  assert.equal($('detail-refresh-status').textContent,'');
  assert.equal(timers.length,0);
});

test('DeepSeek recommendations render before review and send only manually verified codes', async () => {
  const {run,$,env}=load('catalyst.js','personal.js');
  env.loadCatalyst=()=>{};
  env.personalReport={workflow:'model-first',connected:true,model:'deepseek-flash',saved:[],job:{id:'job-1',state:'done',result:{
    summary:'研究摘要',impact:'positive',check:'核对公告',stocks:[
      {id:0,name:'模型推荐示例',code:'688999',relationship:'supply_chain',impact:'positive',reason:'供应链假设',verify:'确认产品用途'},
      {id:1,name:'代码待核示例',code:'',relationship:'peer',impact:'mixed',reason:'同业传导'}
    ]}}};
  run("personalView.id='job-1'; paintPersonal(personalReport)");
  assert.match($('personal-results').innerHTML,/模型推荐示例.*688999.*产业链关联/);
  assert.match($('personal-results').innerHTML,/代码待核示例.*代码待核/);
  assert.match($('personal-results').innerHTML,/核验要点 确认产品用途/);
  assert.match($('personal-status').textContent,/推荐 2 只 · 待你核验/);
  const requests=[];
  env.workbenchRequest=async (route,data)=>{
    requests.push([route,data]);
    return data ? {targetDay:'2026-12-07',stocks:[{}]} : {workflow:'model-first',connected:true,model:'deepseek-flash',saved:[]};
  };
  await $('personal-results').listeners.submit({preventDefault(){},target:{
    querySelector:selector=>selector.startsWith('input')?{value:'６００４８９'}:{},querySelectorAll:()=>[{value:'0'}]}});
  assert.equal(requests[0][0],'/catalyst-personal-confirm');
  assert.equal(JSON.stringify(requests[0][1]),'{"id":"job-1","selected":[{"id":0,"code":"600489"}]}');
  assert.match($('personal-status').textContent,/已保存 1 只已核验标的/);
});

test('catalyst hides wholly stale sector prices, shows fresh coverage, and keeps DeepSeek folded until use', () => {
  const template=fs.readFileSync(path.join(__dirname,'..','web','templates','index.html'),'utf8');
  assert.match(template,/<details id="personal-research" class="personal-research" hidden>\s*<summary><strong>DeepSeek/);
  const css=fs.readFileSync(path.join(__dirname,'..','web','styles','panels.css'),'utf8');
  assert.match(css,/th:nth-child\(5\).*padding-inline-end:16px/);
  assert.match(css,/button\[data-catalyst-add\] \{white-space:nowrap\}/);
  const {run,$,env}=load('catalyst.js','personal.js');
  env.sector={title:'美股半导体',session:'2026-12-03',change:3.02,relative:2.98,provider:'腾讯',benchmarkProvider:'腾讯',stale:true};
  run('paintResearch({usSectors:[sector]})');
  assert.equal($('catalyst-us-sectors').hidden,true);
  run('paintResearch({usSectors:[{...sector,stale:false}]})');
  assert.equal($('catalyst-us-sectors').hidden,false);
  assert.match($('catalyst-us-sectors').innerHTML,/2026-12-03 美股收盘.*腾讯/);
  run("paintPersonal({workflow:'model-first',connected:true,job:{state:'running'}})");
  assert.equal($('personal-research').open,true);
});

test('catalyst rejection is never tagged as a different event entering the pool', () => {
  const {run}=load('catalyst.js');
  const card=run(`researchCard({kind:'合同',title:'次要公告',status:'rejected',evidence:[],targets:[
    {symbol:'sh600000',name:'样本',inCandidatePool:true,shadow:false,evidenceStatus:'rejection',state:'金额不足'}
  ]})`);
  assert.match(card,/金额不足/);
  assert.doesNotMatch(card,/其他事件入池/);
});

test('catalyst view removes duplicate audit cards and news digests from an older archive', () => {
  const {run,$,env}=load('catalyst.js');
  env.archive={
    rejections:[{symbol:'sh600000',event:{source:'cninfo',title:'小额中标公告'}}],
    research:[
      {status:'lead',title:'财联社12月4日早间新闻精选',targets:[],evidence:[]},
      {status:'verified',title:'小额中标公告',targets:[{symbol:'sh600000',evidenceStatus:'rejection'}],evidence:[]},
      {status:'verified',title:'重大中标公告',targets:[{symbol:'sh600000',evidenceStatus:'candidate'}],evidence:[]}
    ]};
  run('paintResearch(archive)');
  assert.match($('catalyst-research').innerHTML,/重大中标公告/);
  assert.doesNotMatch($('catalyst-research').innerHTML,/新闻精选|小额中标公告/);
});

test('sprite defaults to distinct stocks, prioritizes catalyst names, and offers sector grouping', () => {
  const {run, $, env}=load('workbench.js','tape-chart.js');
  const panels={};
  env.capture=(node, html)=>{
    const id=['sprite-stocks','sprite-events'].find(name=>$(name)===node);
    if (id) panels[id]=html;
  };
  $('sprite-issues').querySelector=()=>$('sprite-issues-list');
  $('sprite-sort').options=[{},{}];
  env.sample={mode:'preview',phase:'离线回看',day:'2026-12-04',rows:[
    {symbol:'sh600000',code:'600000',name:'样本强势',quote:{change:8}},
    {symbol:'sz300005',code:'300005',name:'双题材',role:'主线容量核心',quote:{change:2}},
    {symbol:'sz300005',code:'300005',name:'双题材',role:'DS研判',catalystReason:'产业链直接关联',pinned:true}
  ],sectors:[
    {kind:'concept',key:'storage',name:'存储芯片',codes:['sz300005','sh600000','sz300005']},
    {kind:'concept',key:'electronics',name:'电子',codes:['sz300005']}
  ]};
  run("wb.page='sprite'; wb.sprite=sample; patchTapeMarkup=capture; paintTapeLists();");
  const flat=panels['sprite-stocks'];
  assert.equal((flat.match(/data-tape-stock="sz300005"/g)||[]).length,1);
  assert.ok(flat.indexOf('双题材')<flat.indexOf('样本强势'));
  assert.match(flat,/DS研判.*产业链直接关联/);
  assert.doesNotMatch(flat,/60 秒积累中|基准待补/);
  assert.doesNotMatch(panels['sprite-events'],/基准待补/);
  assert.equal($('workbench-mode').textContent,'离线预览模式');
  env.sample.events=[{kind:'板块集体异动',stage:'2进3 换手回封',time:1,symbol:'sz300005',sectorName:'电子',members:['a','b']}];
  run('paintTapeLists()');
  assert.match(panels['sprite-events'],/<strong>板块集体异动<\/strong>/);
  assert.doesNotMatch(panels['sprite-events'],/2进3/);
  $('sprite-pool-view').value='sectors';
  run('paintTapeLists()');
  assert.equal((panels['sprite-stocks'].match(/data-tape-stock="sz300005"/g)||[]).length,2);
  assert.match(panels['sprite-stocks'],/存储芯片.*电子/);
  run("wb.sprite={...sample,mode:'live',phase:'监控中'}; paintTapeLists()");
  assert.equal($('workbench-mode').textContent,'实盘监控中');
  assert.match(panels['sprite-stocks'],/60 秒积累中/);
  env.served=true;
  run("wb.page='review';paintRefreshButton('idle');paintWorkbenchMode(wb.sprite)");
  assert.equal($('workbench-refresh').textContent,'刷新收盘归档');
  assert.equal($('workbench-mode').hidden,true);
});

test('active tape ordering lifts a recent event without outranking a pinned stock', () => {
  const {run}=load('workbench.js');
  const order=run(`orderTapeRows([
    {code:'000001',symbol:'a',quote:{change:9}},{code:'000002',symbol:'b',quote:{change:1}},
    {code:'000003',symbol:'c',quote:{change:0},pinned:true}
  ], [{symbol:'b',time:850},{symbol:'a',time:1100}], 'gain',1000).map(row=>row.symbol)`);
  assert.deepEqual(Array.from(order),['c','b','a']);
});

test('tape prices are asymmetric and bounded; stock markers merge without sector events', () => {
  const {run}=load('workbench.js','tape-chart.js');
  const range=run("tapeRange({symbol:'sz300001',reference:10},[10,11.8,null])");
  assert.ok(range.minValue>9.8 && range.maxValue>11.8 && range.maxValue<=12);
  const capped=run("tapeRange({symbol:'sh600000',reference:10,quote:{upper:11}},[3,25])");
  assert.deepEqual([capped.minValue,capped.maxValue],[9,11]);
  assert.equal(run('tapeSlots.length'),242);
  assert.equal(run('tapeSlots[0]+","+tapeSlots[120]+","+tapeSlots[121]+","+tapeSlots.at(-1)'), '570,690,780,900');
  const markers=run(`tapeMarkers(['扫板冲板','分歧转一致','板块集体异动','扫板冲板'].map(kind=>({
    time:Date.parse('2026-12-04T10:20:05+08:00')/1000,kind,stage:kind==='分歧转一致'?'换手回封':undefined
  })),slot=>slot,'red')`);
  assert.equal(markers.length,1);
  assert.deepEqual([markers[0].time,markers[0].shape,markers[0].text],[621,'arrowUp','扫板冲板 / 换手回封']);
});

test('abandoned catalyst is secondary and a saved watched lead can queue for the next trading day', () => {
  const {run}=load('catalyst.js','personal.js');
  assert.doesNotMatch(run("catalystWatch({symbol:'sz000858',decision:{state:'abandon'}},true)"),/action-primary/);
  assert.match(run("catalystWatch({symbol:'sz000858',decision:{state:'observe'}},true)"),/action-primary/);
  const markup=run(`personalView.day='2026-12-04';personalSavedCard({id:'x',topics:[],stocks:[
    {name:'股票',code:'600000',entry:0,flow:{watch:true,owned:true,queue:'2026-12-04'}}]})`);
  assert.match(markup,/data-personal-action="queue"[^>]+>排入下一交易日催化池/);
});

test('seat catalogue uses alias warning badges and compact controls retain their theme rules', () => {
  const {run,$}=load('review.js');
  run(`seatCatalogue.rows=[{key:'x',name:'样本席位',aliases:[{name:'拉萨系',style:'retail'},{name:'警示席位',style:'negative'}]}];renderSeatCatalogue()`);
  assert.match($('seat-catalogue-rows').innerHTML,/seat-signal" data-style="retail">拉萨系/);
  assert.match($('seat-catalogue-rows').innerHTML,/seat-signal" data-style="negative">警示席位/);
  const css=name=>fs.readFileSync(path.join(__dirname,'..','web','styles',name),'utf8');
  assert.match(css('base.css'),/\.metric-strip strong\s*\{[^}]*text-overflow:ellipsis/);
  assert.match(css('panels.css'),/\.catalyst-research-grid\s*\{[^}]*align-items:start/);
  assert.match(css('panels.css'),/\.reset:where\(:not\(\.action-primary,\.action-ghost\)\)/);
  assert.match(css('panels.css'),/\.sprite-pool-controls select\s*\{[^}]*white-space:nowrap/);
});

test('seat history shows immediately and retains the selected catalogue row', async () => {
  const {run,$,env}=load('review.js');
  run("seatCatalogue.rows.push({key:'seat-one', name:'示例营业部', kind:'branch', aliases:[]})");
  const dialog=$('seat-history');
  dialog.showModal=()=>{dialog.open=true;};
  const row = new Element('TR');
  const button = new Element('BUTTON');
  Object.defineProperty(button,'dataset',{value:{seatKey:'seat-one'}});
  button.closest=()=>row;
  let scrolled=false;
  button.scrollIntoView=()=>{scrolled=true;};
  $('seat-catalogue-rows').querySelectorAll=()=>[button];
  env.served=true;
  let finish;
  env.fetch=()=>new Promise(resolve=>{finish=resolve;});
  const opening=run("openSeatHistory('seat-one')");
  assert.equal(dialog.open,true);
  assert.equal(row.getAttribute('data-selected'),'true');
  assert.equal(scrolled,true);
  assert.match($('seat-history-content').innerHTML,/正在读取/);
  finish({ok:true,json:async()=>({records:[{day:'2026-12-03',name:'样本股份',code:'600000',buy:1,sell:0,net:1}]})});
  await opening;
  assert.match($('seat-history-content').innerHTML,/样本股份/);
});

test('watch rows show one role, at most two named concepts and a separate overflow count', () => {
  const {run,$,env}=load('watch.js');
  env.pool={stocks:[{name:'示例',code:'600000',symbol:'sh600000',primaryRole:'前排连板',volumeRatio:1.66,
    tags:['算力','光模块','数据中心'].map(name=>({sector:'concept:'+name,role:'前排连板'}))}],sectors:[]};
  env.lhbBadges=()=>'';
  run('renderWatchRows(pool)');
  assert.equal(($('watch-rows').innerHTML.match(/data-role-label/g)||[]).length,1);
  assert.match($('watch-rows').innerHTML,/算力.*光模块.*>\+1</);
  assert.match($('watch-rows').innerHTML,/1.66×/);
});

test('DeepSeek stock links use editable codes and routed actions update the catalyst preview date', async () => {
  const {run,$,env}=load('catalyst.js','personal.js');
  env.loadCatalyst=()=>{};
  env.openCatalystStock=(stock,day)=>{env.opened=[stock.symbol,day]};
  const report={workflow:'model-first',flowVersion:2,day:'2026-12-04',connected:true,saved:[],job:{
    id:'two-paths',state:'done',result:{impact:'positive',summary:'研究摘要',
      stocks:[{id:0,code:'600489',name:'中金黄金',reason:'产能传导',relationship:'direct'}]},
  }};
  env.report=report;
  run("personalView.id='two-paths'; paintPersonal(report)");
  assert.match($('personal-results').innerHTML,/data-personal-stock="600489"/);
  assert.match($('personal-results').innerHTML,/加入今日盯盘（短线精灵）.*排入盘前催化池/);
  const button={dataset:{personalStock:'600489',personalName:'中金黄金',personalCodeField:'code-0'},
    closest:()=>({querySelector:()=>({value:'６００５４７'})})};
  $('personal-results').listeners.click({target:{closest:()=>button}});
  assert.deepEqual(env.opened,['sh600547','2026-12-04']);
  const note={id:'two-paths',approvedAt:'2026-12-04T10:00:00+08:00',summary:'研究摘要',impact:'positive',topics:[],
    targetDay:'2026-12-07',stocks:[{entry:0,name:'中金黄金',code:'600489',reason:'产能传导',
      flow:{watch:true,owned:true,queue:'2026-12-07'}}]};
  let command;
  env.workbenchRequest=async (url,payload)=>{if (payload) {command=payload; return note}
    return {...report,saved:[note]}};
  await $('personal-results').listeners.submit({preventDefault(){},submitter:{value:'catalyst'},target:{
    querySelector:()=>({value:'600489'}),querySelectorAll:()=>[{value:'0'}]}});
  assert.equal(command.intent,'catalyst');
  assert.equal(run('catalystView.day'),'2026-12-07');
  assert.match($('personal-saved').innerHTML,/研究摘要.*产能传导.*已入今日盯盘.*已排入 2026-12-07 催化池/);
});

test('DeepSeek remembers a verified key and exposes replace and forget actions without prefilling it', async () => {
  const {run,$,env}=load('catalyst.js','personal.js');
  const template=fs.readFileSync(path.join(__dirname,'..','web','templates','index.html'),'utf8');
  assert.match(template,/<input type="password" id="personal-token"[^>]*autocomplete="off"/);
  assert.match(template,/<input type="checkbox" id="personal-remember-token"[^>]*checked/);
  const base={workflow:'model-first',model:'deepseek-flash',credentialPersistence:'keychain',saved:[]};
  env.report={...base,connected:false,remembered:false};
  const requests=[];
  env.workbenchRequest=async (route,payload)=>{
    if (route==='/deepseek-connect' || route==='/deepseek-forget') {
      requests.push([route,payload]);
      env.report={...base,connected:route==='/deepseek-connect',remembered:Boolean(payload.remember)};
    }
    return env.report;
  };
  run('paintPersonal(report)');
  assert.equal($('personal-remember-option').hidden,false);
  const input=$('personal-token');
  input.focus=()=>{};
  input.value='  sk-fixture-abcdefghijklmnopqrst  ';
  $('personal-remember-token').checked=true;
  await $('personal-connect').listeners.submit({preventDefault(){}});
  assert.equal(requests[0][0],'/deepseek-connect');
  assert.equal(requests[0][1].token,'sk-fixture-abcdefghijklmnopqrst');
  assert.equal(requests[0][1].remember,true);
  assert.equal(input.value,'');
  assert.equal($('personal-connect').hidden,true);
  assert.match($('personal-connection').textContent,/已存入 macOS 钥匙串/);
  assert.equal($('personal-remember-current').hidden,true);
  $('personal-change-token').listeners.click();
  assert.equal($('personal-connect').hidden,false);
  assert.equal(input.value,'');
  $('personal-change-token').focus=()=>{};
  $('personal-cancel-token').listeners.click();
  assert.equal($('personal-connect').hidden,true);
  await $('personal-forget-token').listeners.click();
  assert.equal(requests[1][0],'/deepseek-forget');
  assert.equal($('personal-connect').hidden,false);
  assert.equal($('personal-submit').disabled,true);
});

test('DeepSeek can save an active key without sending it again and supports older services', async () => {
  const {run,$,env}=load('catalyst.js','personal.js');
  const base={workflow:'model-first',connected:true,model:'deepseek-flash',saved:[]};
  env.report={...base,credentialPersistence:'keychain',remembered:false};
  const requests=[];
  env.workbenchRequest=async (route,payload)=>{
    if (route==='/deepseek-connect') {
      requests.push(payload);
      env.report={...env.report,remembered:Boolean(payload.remember)};
    }
    return env.report;
  };
  run('paintPersonal(report)');
  assert.equal($('personal-remember-current').hidden,false);
  await $('personal-remember-current').listeners.click();
  assert.equal(JSON.stringify(requests[0]),'{"remember":true}');
  env.report={...base,connected:false};
  run('paintPersonal(report)');
  assert.equal($('personal-remember-option').hidden,true);
  assert.equal($('personal-credential-actions').hidden,true);
  $('personal-token').value='sk-fixture-for-legacy';
  await $('personal-connect').listeners.submit({preventDefault(){}});
  assert.equal(JSON.stringify(requests[1]),'{"token":"sk-fixture-for-legacy"}');
});

test('DeepSeek can forget a stored key while a session-only replacement is connected', () => {
  const {run,$,env}=load('catalyst.js','personal.js');
  env.report={workflow:'model-first',connected:true,model:'deepseek-flash',saved:[],credentialPersistence:'keychain',
    remembered:false,hasSavedKey:true,credentialNotice:'当前仅连接本次'};
  run('paintPersonal(report)');
  assert.equal($('personal-forget-token').hidden,false);
  assert.equal($('personal-remember-current').hidden,false);
  assert.doesNotMatch($('personal-connection').textContent,/已存入/);
  assert.equal($('personal-credential-notice').textContent,'当前仅连接本次');
});

test('watch rejection appears beside a saved stock without hiding its next-session queue', () => {
  const {run, $, env}=load('catalyst.js','personal.js');
  env.report={workflow:'model-first',day:'2026-12-04',flowVersion:2,saved:[{id:'saved',topics:[],stocks:[
    {name:'五粮液',code:'000858',entry:0,watchError:'催化与研判的 6 个独立席位已满',
      flow:{watch:false, queue:'2026-12-07', reason:'催化与研判的 6 个独立席位已满'}}
  ]}]};
  run('paintPersonal(report)');
  assert.match($('personal-saved').innerHTML,/已排入 2026-12-07 催化池.*未加入今日盯盘 · 催化与研判的 6 个独立席位已满/);
  const row=env.report.saved[0].stocks[0];
  env.report.watchUncapped=true;
  row.flow.watchError=null;
  run('paintPersonal(report)');
  assert.match($('personal-saved').innerHTML,/已排入 2026-12-07 催化池/);
  assert.doesNotMatch($('personal-saved').innerHTML,/席位已满/);
  row.flow.watchError='停牌，当日无法盯盘';
  run('paintPersonal(report)');
  assert.match($('personal-saved').innerHTML,/未加入今日盯盘 · 停牌，当日无法盯盘/);
});

test('joining today watch reports progress on that row then displays the server outcome', async () => {
  const {run, $, env}=load('catalyst.js','personal.js');
  const note={id:'saved',topics:[],stocks:[{name:'山西汾酒',code:'600809',entry:0,
    flow:{watch:false,queue:'2026-12-07',watchError:null}}]};
  env.report={workflow:'model-first',day:'2026-12-04',flowVersion:2,saved:[note]};
  run('paintPersonal(report)');
  let calls=0;
  let complete;
  env.loadCatalyst=()=>{};
  env.workbenchRequest=async (url,body)=>{
    if (url==='/catalyst-personal-action') {
      calls++;
      assert.equal(body.action,'watch');
      assert.equal(body.entry,0);
      return new Promise(resolve=>{ complete=resolve; });
    }
    return env.report;
  };
  const status={hidden:true, textContent:''};
  const controls=[];
  const entryRow={querySelector:()=>status,querySelectorAll:()=>controls};
  const button={dataset:{personalNote:'saved',personalEntry:'0',personalAction:'watch'},closest:()=>entryRow};
  controls.push(button,{});
  const event={target:{closest:selector=>selector==='[data-personal-action]' ? button : null}};
  const clicking=$('personal-saved').listeners.click(event);
  await $('personal-saved').listeners.click(event);
  assert.equal(calls,1);
  assert.equal(status.hidden,false);
  assert.equal(status.textContent,'正在加入今日盯盘…');
  assert.ok(controls.every(control=>control.disabled));
  note.stocks[0].flow={watch:true,owned:true,queue:'2026-12-07',watchError:null};
  complete(note);
  await clicking;
  assert.ok(controls.every(control=>!control.disabled));
  assert.equal(status.textContent,'已入今日盯盘');
  assert.match($('personal-saved').innerHTML,/已入今日盯盘.*已排入 2026-12-07 催化池/);
});
