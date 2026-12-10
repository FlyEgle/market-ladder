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
  const overrides = typeof files[0] === 'object' ? files.shift() : {};
  const elements = new Map();
  const $ = id => {
    if (id in overrides) return overrides[id];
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
  if (files.some(file=>['overview.js','stock-dialog.js','watch.js'].includes(file)) && !files.includes('board-review.js'))
    files.unshift('board-review.js');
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

test('floor tape shows turnover, failure warning and risk-gated seats', () => {
  const {run,$,env}=load('overview.js','limit-radar.js');
  env.frame={seatsOpen:true,metrics:{floorFailed:2,floorUnsealed:1},floors:[
    {symbol:'sh600001',name:'示例',labels:['原5板'],concepts:['信创'],riskBlocked:true,state:'回封跌停',
     amount60:17000000,rebound:0,aboveVwap:false},
    {symbol:'sh688001',name:'科创示例',labels:['容量Top100'],concepts:[],state:'撬板转强',aboveVwap:true}]};
  run('renderFloorPanel(frame,true);renderLimitMetrics(frame)');
  const html=$('limit-floor-events').innerHTML;
  assert.match(html,/原5板.*基本面排雷/);
  assert.match(html,/sh600001" data-action="add" disabled/);
  assert.match(html,/sh688001" data-action="add">加入临时席位/);
  assert.match(html,/data-radar-stock="sh688001"/);
  assert.match(html,/站上VWAP/);
  assert.match($('kpis').innerHTML,/撬板稳住 1 · 回封埋人 2/);
  assert.match($('kpis').innerHTML,/回封偏多/);
});

test('floor watch displays all-name count and separate live queue values', () => {
  const {run,$,env}=load('limit-radar.js');
  env.frame={metrics:{floorWatchCount:12},floorWatch:[{symbol:'sh600001',name:'样例',labels:['原5板'],
    concepts:['信创'],sell_seal_now:80250000,sell_seal_peak:114000000,amount60:15000000,updated:1800000000,riskBlocked:true}]};
  run('renderFloorPanel(frame,true)');
  assert.match($('limit-floor-watch-title').textContent,/高辨识度封死 12 只.*展示 1 只/);
  const list=$('limit-floor-watch-rows').innerHTML;
  assert.match(list,/封单 80250000 \/ 峰 114000000/);
  assert.match(list,/基本面排雷/);
  assert.doesNotMatch(list,/data-limit-seat/);
  assert.doesNotMatch($('limit-floor-events').innerHTML,/原5板/);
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
  run("wb.sprite.phase='收盘回看'; paintTapeLists()");
  assert.equal($('workbench-mode').textContent,'服务在线 · 收盘回看');
  assert.doesNotMatch(panels['sprite-stocks'],/60 秒积累中/);
  assert.doesNotMatch($('sprite-health').textContent,/有效报价 0\//);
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

test('rotation matrix distinguishes zero from missing history and submits a dated core basket', async () => {
  const {run,$,env}=load('watch.js');
  const pool={targetDate:'2026-12-08',stocks:[],roles:[],sectors:[],issues:[]};
  const group={key:'concept:测试',name:'测试',state:'潜伏异动',
    history:[{day:'2026-12-07',excess:0,relVolRatio:1.25,ma20Breadth:.6}],
    members:[{symbol:'sh600001',code:'600001',name:'样本',change:3,volRatio:1.5,aboveMA20:true}]};
  const session={date:'2026-12-07',observation:pool,clusterRotation:{dates:['2026-12-04','2026-12-07'],clusters:[group]}};
  env.selected=()=>session; env.served=true;
  $('rotation-panel').open=true;
  $('watch-sectors').contains=()=>false;
  $('watch-issues').querySelector=()=>new Element();
  run('renderRotation(selected())');
  assert.match($('rotation-matrix').innerHTML,/class="missing">·/);
  assert.match($('rotation-matrix').innerHTML,/>0.00%/);
  session.clusterRotation.archivedDates=['2026-12-07'];
  run('renderRotation(selected())');
  assert.match($('rotation-summary').textContent,/1 \/ 2 个交易日（12-04 缺当日板块归档）/);
  assert.doesNotMatch($('rotation-matrix').innerHTML,/>12-04</);
  $('rotation-show-gaps').checked=true; $('rotation-show-gaps').listeners.change();
  assert.match($('rotation-matrix').innerHTML,/>12-04</);
  assert.match($('rotation-matrix').innerHTML,/title="缺少当日板块归档" class="missing">·/);
  assert.match($('rotation-summary').textContent,/1 \/ 2 个交易日/);
  assert.match($('rotation-matrix').innerHTML,/>0.00%/);
  $('rotation-metric').value='relVolRatio'; $('rotation-metric').listeners.change();
  assert.match($('rotation-matrix').innerHTML,/1.25×/);
  $('rotation-matrix').listeners.click({target:{closest:()=>({dataset:{rotationGroup:group.key}})}});
  assert.match($('rotation-members').innerHTML,/前 3 只加入次日观察池.*样本.*600001/s);
  const calls=[];
  env.workbenchRequest=async (url,body)=>{calls.push([url,{...body}]);return pool};
  await run("addRotationStocks('600001')");
  await run("addRotationStocks('')");
  assert.deepEqual(calls,[['/cluster-watch',{day:pool.targetDate,cluster:group.key,code:'600001'}],
    ['/cluster-watch',{day:pool.targetDate,cluster:group.key}]]);
  assert.equal($('rotation-status').textContent,'已更新次日观察池');
  env.served=false; run('renderRotation(selected())');
  assert.doesNotMatch($('rotation-members').innerHTML,/data-rotation-add/);
});

test('attention strip shows sample counts and saves optional weekly inputs independently',async () => {
  const {run,$,env}=load('review.js');
  const session={date:'2026-12-07',marketAttention:{status:'沉淀中',hotDays:1,amount_pct250:.09,median_turnover:1.84}};
  env.selected=()=>session;env.data=[session];env.served=true;
  run('renderAttention(selected())');
  assert.match($('attention-metrics').innerHTML,/9.0%.*1.84%.*1 个交易日/s);
  assert.equal($('attention-state').textContent,'沉淀中');
  $('attention-wechat').value='0'; $('attention-note').value='周度观察';
  let posted;
  env.workbenchRequest=async(url,body)=>{posted=[url,{...body}];return {...session.marketAttention,day:body.day,latestWechat:0,wechatWeeks:1}};
  await $('attention-form').listeners.submit({preventDefault(){}});
  assert.deepEqual(posted,['/attention-manual',{day:session.date,wechat_index:0,note:'周度观察'}]);
  assert.match($('attention-metrics').innerHTML,/1 \/ 8 周/);
  assert.match($('attention-message').textContent,/已记录 2026-12-07/);
});

test('live basket preserves yesterday status and adds a member under the live trading date',async () => {
  const {run,$,env}=load('limit-radar.js');
  env.selected=()=>({date:'2026-12-04'});
  env.liveLimits={date:'2026-12-07',seatsOpen:true,liveSectors:[{key:'concept:测试',name:'测试板块',excess:2.3,
    previousState:'潜伏异动',liveVolRatio:1.45,members:[{symbol:'sh600001',name:'样本',change:3}]}]};
  run("renderLimitPanel(liveLimits,true);syncLimitRadar=()=>{}");
  assert.match($('limit-rotation').innerHTML,/测试板块.*1.45×.*昨日潜伏异动.*样本.*加入临时席位/s);
  let sent;env.workbenchRequest=async(url,body)=>{sent=[url,{...body}];return {message:'已入席位'}};
  const button={dataset:{limitSeat:'sh600001',action:'add',basket:'concept:测试'}};
  await $('limit-panel').listeners.click({target:{closest:()=>button},stopPropagation(){}});
  assert.deepEqual(sent,['/limit-seat',{day:env.liveLimits.date,symbol:'sh600001',action:'add',cluster:'concept:测试'}]);
  assert.equal($('limit-action-status').textContent,'已入席位');
  env.liveLimits.status='收盘核验';delete env.liveLimits.liveSectors;
  run('renderLimitPanel(liveLimits,true)');
  assert.match($('limit-rotation').innerHTML,/已收盘.*下一交易日 09:35/);
  assert.doesNotMatch($('limit-rotation').innerHTML,/等待覆盖/);
});

test('matrix and radar clean only industry labels and preserve the raw basket key for actions', () => {
  const {run,$,env}=load('watch.js','limit-radar.js');
  const group={key:'industry:C15酒、饮料',name:'C15酒、饮料',state:'承接确认',history:[],members:[]};
  const concept={...group,key:'concept:C15概念',name:'C15概念'};
  env.cleanIndustry=name=>name.replace(/^[A-Z]\d{2}\s*/,'');
  env.session={date:'2026-12-07',clusterRotation:{dates:['2026-12-07'],clusters:[group,concept]}};
  $('rotation-panel').open=true;
  run("rotationView.day=session.date;rotationView.group=session.clusterRotation.clusters[0].key;renderRotation(session)");
  assert.match($('rotation-matrix').innerHTML,/data-rotation-group="industry:C15酒、饮料"[^>]*>酒、饮料</);
  assert.match($('rotation-matrix').innerHTML,/>C15概念</);
  assert.match($('rotation-members').innerHTML,/<h3>酒、饮料 ·/);
  env.frame={liveSectors:[{...group,previousState:group.state,liveVolRatio:.8,liveRelVolRatio:1.45,excess:3}]};
  run('renderLimitPanel(frame,true)');
  assert.match($('limit-rotation').innerHTML,/data-basket="industry:C15酒、饮料".*<summary>酒、饮料 ·.*相对放量 1.45×/);
});

test('cluster role and industry basket filters include a tagged technical stock exactly once', () => {
  const {run,$,env}=load('watch.js','review.js');
  const key='cluster:industry:C15酒', role='产业潜伏核心';
  const stock=(code,name,primaryRole,tags)=>({symbol:'sh'+code,code,name,primaryRole,tags});
  const pool={targetDate:'2026-12-08',issues:[],roles:['前排连板',role],stocks:[
    stock('600001','原有技术股','前排连板',[{role:'前排连板',sector:'focus:x'},{role,sector:key}]),
    stock('600002','矩阵扩展股',role,[{role,sector:key}]),
    stock('600003','其他股票','前排连板',[{role:'前排连板',sector:'focus:x'}])],
    sectors:[{key,kind:'cluster',name:'C15酒',codes:['sh600001','sh600002']}]};
  env.session={date:'2026-12-07',observation:pool};env.selected=()=>env.session;
  env.cleanIndustry=s=>s.replace(/^[A-Z]\d{2}/,'');
  $('watch-sectors').contains=()=>false;
  $('watch-issues').querySelector=()=>new Element();
  run('renderWatch(session)');
  assert.match($('watch-date').textContent,/产业潜伏核心 2 只/);
  $('watch-roles').listeners.click({target:{closest:()=>({dataset:{watchRole:role}})}});
  $('watch-sectors').listeners.click({target:{closest:()=>({dataset:{watchSector:key}})}});
  assert.match($('watch-count').textContent,/2 \/ 3/);
  assert.match($('watch-rows').innerHTML,/原有技术股.*前排连板.*矩阵扩展股/s);
  assert.doesNotMatch($('watch-rows').innerHTML,/其他股票/);
  assert.match($('watch-sectors').innerHTML,/title="酒">潜伏 · 酒</);
});

test('backdated attention edit reloads the viewed as-of date without applying future weekly values',async () => {
  const {run,$,env}=load('review.js');
  const before={date:'2026-12-01',marketAttention:{latestWechat:1}};
  const edited={date:'2026-12-03'},current={date:'2026-12-07',marketAttention:{latestWechat:2}};
  env.data=[before,edited,current];env.selected=()=>current;env.served=true;
  run('renderAttention(selected())');
  $('attention-day').value=edited.date;$('attention-wechat').value='123';
  const requests=[];
  env.workbenchRequest=async (url,body)=>{
    requests.push(url);
    return body ? {day:edited.date,latestWechat:123,wechatDay:edited.date,wechatWeeks:1}
      : {day:current.date,latestWechat:456,wechatDay:'2026-12-04',wechatWeeks:2,amount_pct250:.81};
  };
  await $('attention-form').listeners.submit({preventDefault(){}});
  assert.deepEqual(requests,['/attention-manual','/attention?day=2026-12-07']);
  assert.equal(before.marketAttention.latestWechat,1);
  assert.equal(edited.marketAttention.latestWechat,123);
  assert.match($('attention-metrics').innerHTML,/81.0%.*456.*2026-12-04 · 2 \/ 8 周/s);
});

test('rotation focus orders confirmed baskets first, shows every focus row, and differentiates all three actions',()=>{
  const {run,$,env}=load('watch.js');
  const members=['600001','600002','600003'].map((code,i)=>({symbol:'sh'+code,code,name:'核心'+i,aboveMA20:i===1,change:i-1}));
  const key='industry:C21家具',other='concept:别组';
  const groups=Array.from({length:22},(_,i)=>({key:'concept:组'+i,name:'异动'+i,state:'潜伏异动',excess:99-i,members,history:[]}));
  groups.push({key,name:'家具',state:'承接确认',excess:.2,members,history:[{day:'2026-12-07',excess:1.2}]},
    {key:other,name:'静默',state:'观察',excess:999,members,history:[]});
  const stocks=[{symbol:'sh600001',tags:[{sector:'cluster:'+key}]},{symbol:'sh600002',tags:[{sector:'cluster:'+other}]}];
  env.session={date:'2026-12-07',clusterRotation:{dates:['2026-12-07'],clusters:groups},observation:{stocks}};
  env.served=true;env.selected=()=>env.session;$('rotation-panel').open=true;
  run('renderRotation(session)');
  const html=$('rotation-matrix').innerHTML,cards=$('rotation-members').innerHTML;
  assert.ok(html.indexOf(key)<html.indexOf('concept:组0'));
  assert.match(html,/异动21/);assert.doesNotMatch(html,/静默/);
  assert.match(html,/--cell-heat:/);assert.equal($('rotation-next').hidden,true);
  assert.match(cards,/600001" disabled>已入本篮子/);
  assert.match(cards,/600002" >已在观察池 · 关联本篮子/);
  assert.match(cards,/600003" >加入次日观察池/);
  for(const mode of ['承接确认','潜伏异动','全部']){
    $('rotation-filters').listeners.click({target:{closest:()=>({dataset:{rotationMode:mode}})}});
    assert.match($('rotation-filters').innerHTML,new RegExp('data-rotation-mode="'+mode+'" aria-pressed="true"'));
    if(mode==='承接确认') assert.doesNotMatch($('rotation-matrix').innerHTML,/异动0/);
    if(mode==='全部') assert.match($('rotation-matrix').innerHTML,/静默/);
  }
});

test('watch sector counts follow role and leave zero-count chips available',()=>{
  const {run,$,env}=load('watch.js','review.js');
  const stock=(symbol,role,sector)=>({symbol,name:symbol,code:symbol.slice(2),primaryRole:role,tags:[{sector,role}]});
  env.session={date:'2026-12-07',observation:{targetDate:'2026-12-08',issues:[],roles:['前排连板','产业潜伏核心'],
    sectors:[{kind:'industry',key:'industry:酒',name:'酒',codes:['sh600001']},{kind:'cluster',key:'cluster:industry:酒',name:'酒',codes:['sh600002']}],
    stocks:[stock('sh600001','前排连板','industry:酒'),stock('sh600002','产业潜伏核心','cluster:industry:酒')]}};
  env.selected=()=>env.session;$('watch-sectors').contains=()=>false;$('watch-issues').querySelector=()=>new Element();
  run('renderWatch(session)');$('watch-roles').listeners.click({target:{closest:()=>({dataset:{watchRole:'前排连板'}})}});
  assert.match($('watch-sectors').innerHTML,/全部<\/strong><small>1 只入池/);
  assert.match($('watch-sectors').innerHTML,/data-watch-sector="cluster:industry:酒" data-empty="true".*潜伏 · 酒.*0 入池/);
});

test('attention weekly history can edit and clear one field without submitting empty form',async()=>{
  const {run,$,env}=load('review.js');
  const record={day:'2026-12-04',wechat_index:80,douyin_index:30,note:'修正'};
  const a={day:'2026-12-07',status:'冰点试错',hotDays:21,wechatWeeks:1,recentWechat:[record],amount_pct60:.12};
  const session={date:a.day,marketAttention:a};env.selected=()=>session;env.data=[session];env.served=true;
  $('attention-wechat').focus=()=>{}; run('renderAttention(selected())');
  assert.equal($('attention-state').getAttribute('data-tone'),'warm');
  assert.equal($('attention-save').disabled,true);
  assert.match($('attention-metrics').innerHTML,/60日分位 12.0%/);
  const calls=[];env.workbenchRequest=async(path,body)=>{calls.push(body); return body?{...record,wechat_index:null}:a};
  await $('attention-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,0);
  $('attention-recent').listeners.click({target:{closest:()=>({dataset:{week:record.day}})}});
  assert.equal($('attention-wechat').value,80);assert.equal($('attention-save').disabled,false);
  await $('attention-clear-wechat').listeners.click();
  assert.deepEqual({...calls[0]},{day:record.day,wechat_index:null});
  assert.equal($('attention-douyin').value,30);
});

test('radar lists expand at whole-row boundaries and contract when counts drop',()=>{
  const {run,$}=load('limit-radar.js');
  run("radarListSize('limit-sectors',9)");
  const more=$('limit-sectors-more');assert.equal(more.hidden,false);
  more.listeners.click();assert.equal($('limit-sectors').getAttribute('data-expanded'),'true');
  run("radarListSize('limit-sectors',3)");assert.equal(more.hidden,true);
  assert.equal($('limit-sectors').getAttribute('data-expanded'),'false');
});

test('archive date switch caches sessions, ignores superseded responses and recovers from failures', async () => {
  const {run,env,$}=load('overview.js');
  Object.assign(env,{served:true,state:{day:'C'},expanded:new Set(),data:[{date:'C'},{date:'B',_stub:true},{date:'A',_stub:true}],
    renderWatch:()=>{},renderResearch:()=>{},reviewing:()=>true,selected:()=>env.data.find(d=>d.date===env.state.day)});
  run('overview=()=>{}; renderFilters=()=>{}');
  const requests=[];
  env.fetch=(url)=>new Promise(resolve=>requests.push({url,resolve}));
  const b=run("selectArchiveDay('B')");
  assert.equal($('trade-day').disabled,true);
  const a=run("selectArchiveDay('A')");
  requests[1].resolve({ok:true,json:async()=>({date:'A',stocks:[]})});
  await a;
  requests[0].resolve({ok:true,json:async()=>({date:'B',stocks:[]})});
  await b;
  assert.equal(env.state.day,'A');
  assert.equal(env.data[1]._stub,true);
  assert.equal($('trade-day').disabled,false);
  await run("selectArchiveDay('C')");
  await run("selectArchiveDay('A')");
  assert.equal(requests.length,2);
  const failure=run("selectArchiveDay('B')");
  requests[2].resolve({ok:false});
  await failure;
  assert.equal($('trade-day').value,'A');
  assert.match($('archive-load-status').textContent,/重新选择/);
});

test('packed current session restores all panels before first render and falls back on older browsers',async()=>{
  const source=fs.readFileSync(path.join(__dirname,'..','web','scripts','hydrate-session.js'),'utf8');
  const panels={clusterRotation:{name:'白酒概念'},capacity:[1,2]};
  const zipped=require('node:zlib').gzipSync(JSON.stringify(panels)).toString('base64');
  const latest={date:'2026-12-07',details:{}};
  for(const supported of [true,false]){
    const data=[{...latest,_panelsGzip:zipped}];
    let fetched=0;
    const context=vm.createContext({data,Uint8Array,atob,Blob,Response,URLSearchParams,
      DecompressionStream:supported?DecompressionStream:undefined,fetch:async()=>{fetched++;return {ok:true,json:async()=>({...latest,...panels})}}});
    await vm.runInContext('(async()=>{'+source+'})()',context);
    assert.equal(JSON.stringify(data[0]),JSON.stringify({...latest,...panels}));
    assert.equal(fetched,supported?0:1);
  }
});

function extensionHarness(api) {
  const fixture=load();
  fixture.env.findElement=fixture.$;
  fixture.env.api=api;
  fixture.env.document.getElementById=()=>true;
  const src=fs.readFileSync(path.join(__dirname,'../web/scripts/extensions.js'),'utf8');
  fixture.run(src.replace('export async function mount','async function mount'));
  return fixture;
}
test('strategy replay is fetched on expansion only, cached across tabs, and renders outstanding or insufficient coverage',async()=>{
  const calls=[];
  const {run,$}=extensionHarness(async route=>{
    calls.push(route);
    const later={return:null,excess:null,remaining:2,covered:0};
    return {through:'2026-12-07',days:5,roles:[{role:'DS研判',samples:2,covered:2,winRate:50}],daily:[{day:'12-07',stocks:[{name:'自选股',symbol:'sz000001',limitUp:false}]}],
      horizons:{1:{samples:1},3:{samples:0},5:{samples:0}},signals:[{day:'12-04',key:'industry:C15酒',name:'C15酒',members:[{name:'冻结甲',symbol:'sh600001'}],horizons:{1:{remaining:0,covered:1,return:null},3:later,5:later}}]};
  });
  assert.deepEqual(calls,[]);
  await run("mount('watch',findElement,String,api,s=>s.replace(/^C15/,''))");
  assert.match($('strategy-result').innerHTML,/日内可买收益/);
  assert.match($('strategy-result').innerHTML,/开盘溢价/);
  assert.match($('strategy-result').innerHTML,/DS研判/);
  assert.match($('strategy-result').innerHTML,/自选股/);
  $('strategy-result').onclick({target:{closest:()=>({dataset:{replayTab:'1'}})}});
  assert.doesNotMatch($('strategy-result').innerHTML,/C15酒/);
  for(const label of ['酒','冻结甲','待满 3 日','覆盖 1/1'])assert.ok($('strategy-result').innerHTML.includes(label));
  await run("mount('watch',findElement,String,api)");
  assert.deepEqual(calls,['/strategy-replay']);
});
test('system panel reflects the maintenance gate, lazy delivery receipts and filters either destination',async()=>{
  const calls=[];
  const health={radar:{status:'收盘核验',source:'通达信',engine:'eltdx',node:'example:7709'},sprite:{total:2,covered:2},catalyst:{},feishu:{group:{}},storage:{bytes:1024,walBytes:0,tables:{detail:{rows:2,days:1}}},canMaintain:false};
  const {run,$}=extensionHarness(async route=>{
    calls.push(route);
    if(route==='/system-health')return health;
    if(route.startsWith('/feishu-cards'))return {day:'2026-12-07',counts:{sent:2},group:{configured:true,counts:{expired:1}},cards:[{title:'发到群里',state:'sent',groupState:'sent'},{title:'群内过期',preview:'**已核** 摘要',state:'sent',groupState:'expired',groupReceipt:{time:'14:00:01',attempt:1,reason:'飞书返回业务拒绝',http:200,code:123}}]};
    return {stocks:[],clusters:[]};
  });
  await run("mount('settings',findElement,String,api)");
  assert.match($('ops-health').innerHTML,/id="ops-maintain" disabled/);
  assert.match($('ops-health').innerHTML,/通达信 · eltdx · example:7709/);
  assert.equal(($('ops-health').innerHTML.match(/class="ops-metric"/g)||[]).length,5);
  assert.ok(!calls.includes('/feishu-cards'));
  $('ops-filter').value='all'; await $('ops-log-refresh').onclick();
  assert.match($('ops-log-rows').innerHTML,/发到群里/);
  $('ops-filter').value='failed';await $('ops-filter').onchange();
  assert.match($('ops-log-rows').innerHTML,/HTTP 200 · 飞书码 123/);
  assert.match($('ops-log-rows').innerHTML,/已核 摘要/);
  assert.doesNotMatch($('ops-log-rows').innerHTML,/\*\*/);
  assert.match($('ops-log-rows').innerHTML,/群内过期/);
  assert.doesNotMatch($('ops-log-rows').innerHTML,/发到群里/);
  $('ops-log-day').value='2026-12-07';await $('ops-log-day').onchange();
  assert.equal(calls.at(-1),'/feishu-cards?day=2026-12-07&state=failed');
});
test('settings updates exclusions, previews rules without saving, edits and deletes a named cluster',async()=>{
  const calls=[];
  const rule={name:'设备',keywords:['机床'],symbols:['600000'],matched:6};
  const {run,$,timers}=extensionHarness(async(route,body)=>{
    if(body)calls.push(JSON.parse(JSON.stringify(body)));
    if(route==='/system-health')return {radar:{},sprite:{},catalyst:{},feishu:{group:{}},storage:{tables:{}}};
    if(route==='/excluded-stocks')return {stocks:body?.action==='add'?[{code:'600001',name:'样本股'}]:[]};
    return {clusters:body?.action==='delete'?[]:[rule],preview:rule};
  });
  await run("mount('settings',findElement,String,api)");
  $('ops-code').value='600001';await $('ops-ex-form').onsubmit({preventDefault(){}});
  assert.match($('ops-ex').innerHTML,/样本股/);
  await $('ops-ex').onclick({target:{closest:()=>({dataset:{remove:'600001'}})}});
  assert.equal(calls.at(-1).action,'remove');
  await $('ops-rules').onclick({target:{closest:()=>({dataset:{edit:'0'}})}});
  assert.equal($('ops-symbols').value,'600000');
  $('ops-name').value='机床设备';$('ops-rule-form').oninput();await timers.pop().call();
  assert.equal(calls.at(-1).action,'preview');assert.match($('ops-preview').textContent,/匹配 6 只/);
  await $('ops-rule-form').onsubmit({preventDefault(){}});
  assert.deepEqual(calls.at(-1),{action:'save',name:'机床设备',symbols:['600000'],keywords:['机床'],originalName:'设备'});
  await $('ops-rules').onclick({target:{closest:()=>({dataset:{delete:'0'}})}});
  assert.deepEqual(calls.at(-1),{action:'delete',name:'设备'});
});
test('holdings can be edited offline and show current price, P/L and distance to stop independently of the watch list', async()=>{
  const {run,$,env}=load(), calls=[];
  const saved={symbol:'sh600000',code:'600000',name:'持仓样本',cost:10,stopLoss:8,lastClose:10.5,quoteDay:'2026-12-04'};
  let frame={};
  Object.assign(env,{getFrame:()=>frame,api:async(path,body)=>{
    calls.push({path,body});
    return {stocks:body?.action==='remove'?[]:[saved]};
  }});
  $('holding-form').reset=()=>{};
  $('holding-cost').focus=()=>{};
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/holdings.js'),'utf8').replace('export function','function'));
  await run('const refreshHoldings=mountHoldings($,esc,api,getFrame);refreshHoldings()');
  assert.match($('holding-list').innerHTML,/5.00%/);
  frame={day:'2026-12-07',rows:[{symbol:saved.symbol,quote:{price:11,vwap:10.75}}]};
  await run('refreshHoldings()');
  assert.match($('holding-list').innerHTML,/10.00%/);
  assert.match($('holding-list').innerHTML,/37.50%/);
  assert.match($('holding-list').innerHTML,/均价上方/);
  await $('holding-list').onclick({target:{closest:()=>({dataset:{edit:saved.code}})}});
  assert.equal($('holding-cost').value,10);
  await $('holding-form').onsubmit({preventDefault(){}});
  assert.equal(calls.at(-1).body.stop_loss,8);
  await $('holding-list').onclick({target:{closest:()=>({dataset:{remove:saved.code}})}});
  assert.equal(calls.at(-1).body.action,'remove');
  assert.match($('holding-list').innerHTML,/尚未设置持仓/);
});

test('archive status shows the child error, log file and upstream retry without an error state', () => {
  const {run,$} = load('workbench.js','tape-chart.js');
  run("paintRefresh({state:'error', day:'2026-12-08', error:'归档进程退出码 7 · 文件写入失败', logPath:'data/logs/refresh.log'})");
  assert.match($('refresh-message').textContent,/退出码 7.*文件写入失败.*refresh\.log/);
  run("paintRefresh({state:'deferred', message:'龙虎榜尚无新增可核验数据', nextRetry:'2099-12-09T00:05:00+08:00'})");
  assert.equal($('refresh-label').textContent,'等待收盘数据');
  assert.match($('refresh-retry').textContent,/自动重试/);
  run("paintRefresh({state:'deferred', day:'2026-12-01', historical:true})");
  assert.match($('refresh-label').textContent,/历史补档/);
  run("paintRefresh({state:'idle'})");
  assert.equal($('refresh-status').hidden,true);
  run("paintRefresh({state:'provisional', day:'2026-12-09'})");
  assert.equal($('refresh-label').textContent,'收盘初版');
});

test('sprite SSE coalesces frames during chart updates, closes when hidden and falls back on error',async()=>{
  const {env,run}=load('workbench.js');
  const streams=[],painted=[],sounds=[];
  let finish;
  env.served=true;
  env.EventSource=class {
    constructor(path){this.path=path;streams.push(this);}
    close(){this.closed=true;}
  };
  env.painted=painted;env.sounds=sounds;
  env.slowChart=()=>new Promise(resolve=>{finish=resolve;});
  run("wb.page='sprite';paintTapeLists=()=>painted.push(wb.sprite.updated);playTapeEvents=s=>sounds.push(s.updated);loadHoldings=()=>{};refreshTapeChart=slowChart;pollTape()");
  const emit=(stream,i)=>stream.onmessage({data:JSON.stringify({updated:i,mode:'live',phase:'监控中'})});
  emit(streams[0],1);emit(streams[0],2);emit(streams[0],3);
  assert.deepEqual(painted,[1]);
  finish();await new Promise(setImmediate);assert.deepEqual(painted,[1,3]);assert.deepEqual(sounds,[1,3]);
  finish();await new Promise(setImmediate);
  env.document.hidden=true;run('syncTapeVisibility()');
  assert.equal(streams[0].closed,true);emit(streams[0],4);
  env.document.hidden=false;run('syncTapeVisibility()');
  assert.equal(streams.length,2);
  let polls=0;env.fallback=async()=>{polls++;return {mode:'live',updated:5};};
  run('workbenchRequest=fallback;refreshTapeChart=async()=>{}');
  streams[1].onerror();await new Promise(setImmediate);
  assert.equal(streams[1].closed,true);assert.equal(polls,1);assert.deepEqual(painted,[1,3,5]);
});

test('radar SSE lease rejects obsolete generations and closes on a final frame',()=>{
  const {env,run}=load('workbench.js','limit-radar.js');
  env.served=true;env.liveLimits=null;
  const streams=[];env.EventSource=class {constructor(path){this.path=path;streams.push(this);}close(){this.closed=true;}};
  env.renderFilters=env.overview=()=>{};run('renderLimitPanel=()=>{};pollLimitRadar(0)');
  assert.equal(streams[0].path,'/events/limit');
  run('radarView.generation++');
  streams[0].onmessage({data:'{"updated":1}'});assert.equal(env.liveLimits,null);
  run("closeStream('limit');pollLimitRadar(1)");
  streams[1].onmessage({data:'{"updated":2,"status":"盘后补录"}'});
  assert.equal(streams[1].closed,true);assert.equal(env.liveLimits.updated,2);
});

test('repeat tape clicks keep the visible series, refit after a real clear and preserve it on failure', async () => {
  const canvas = new Element();
  canvas.getBoundingClientRect = () => ({width:640,height:320});
  const {run,env,$} = load({'sprite-canvas':canvas},'workbench.js','tape-chart.js');
  $('sprite-time-axis').style = {};
  const sizes = [];
  let fits = 0, finish;
  const noop = () => {};
  const line = {setData:values=>sizes.push(values.length), setMarkers:noop, applyOptions:noop,
    createPriceLine:()=>({}),removePriceLine:noop};
  env.api={resize:noop,applyOptions:noop,timeScale:()=>({fitContent:()=>++fits}),priceScale:()=>({width:()=>40})};
  env.line = line;
  env.window.LightweightCharts = {ColorType:{Solid:0},LineStyle:{Dashed:1}};
  env.chartPalette = () => ({});
  env.payload={reference:10,minute:[[600,10,10,100]],ticks:[],median:[[600,170]],index:[],events:[],baselineSource:'5分钟折算基准'};
  run(`Object.assign(tapeChart,{api,priceSeries:line,vwap:line,index:line,axis:line,volume:line,median:line});
    wb.page='sprite'; wb.sprite={day:'2026-12-09',rows:[{symbol:'sh600000',reference:10},{symbol:'sz000001',reference:10}]};
    paintTapeLists=()=>{}; workbenchRequest=async()=>({...payload});`);
  await run("selectTapeStock('sh600000')");
  assert.equal(fits,1);
  const painted = sizes.length;
  env.waiting = () => new Promise(resolve=>{finish=resolve});
  const pending = run("workbenchRequest=waiting; selectTapeStock('sh600000')");
  assert.equal(sizes.length,painted);
  assert.equal(run('wb.chart.minute.length'),1);
  finish({...env.payload});
  await pending;
  assert.equal(fits,1);
  await run("workbenchRequest=async()=>{throw Error('网络中断')}; selectTapeStock('sh600000')");
  assert.match($('sprite-chart-note').textContent,/网络中断.*保留/);
  assert.ok(run("tapeChart.readouts.size===1 && wb.chart.minute.length===1"));
  run('wb.chart=null; paintTapeChart()');
  assert.ok(run('tapeChart.symbol===null && tapeChart.day===null'));
  await run("workbenchRequest=async()=>({...payload}); selectTapeStock('sh600000')");
  assert.equal(fits,2);
  let release;
  env.slow=()=>new Promise(resolve=>{release=resolve});
  const outdated=run("workbenchRequest=slow; selectTapeStock('sz000001')");
  await run("workbenchRequest=async()=>({...payload}); selectTapeStock('sh600000')");
  release({...env.payload,minute:[[600,17,17,700]]});
  await outdated;
  assert.equal(run('wb.chart.minute[0][1]'),10);
  assert.match($('sprite-baseline-label').textContent,/折线.*20 日.*中位数.*5分钟折算/);
  assert.match(fs.readFileSync(path.join(__dirname,'../web/templates/sprite_panel.html'),'utf8'),/下方柱：每分钟成交额/);
});

test('live radar opens the detail endpoint on the radar date and keeps its same-day quote', async () => {
  const {run,$,env}=load('limit-radar.js','stock-dialog.js','stock-chart.js');
  env.served=true;
  env.selected=()=>({date:'2026-12-08'});
  env.state={limitLive:true};
  env.liveLimits={date:'2026-12-09',stocks:[{symbol:'sh600000',name:'浦发银行',close:11.1,upper:11.1,
    change:10,openTimes:2,sealAmount:2e8,firstSeal:'09:46:20'}]};
  $('detail').showModal=()=>{$('detail').open=true};
  run('stopChartDrag=()=>{};showFeed=()=>{};showMarketChart=()=>{};showStockFacts=()=>{};');
  let request;
  env.fetch=async url=>{request=new URL('http://local'+url);return {ok:true,json:async()=>({
    adjustment:'2',day:[['2026-12-08']],intraday:[],intradayDay:'2026-12-09',intradayLive:true,
    stock:{upper:10,close:9,openTimes:0}})};};
  await $('limit-panel').listeners.click({stopPropagation(){},target:{closest:()=>({dataset:{radarStock:'sh600000'}})}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(request.pathname,'/stock-detail');
  assert.deepEqual([request.searchParams.get('day'),request.searchParams.get('context')],['2026-12-09','radar']);
  assert.deepEqual(Array.from(run('[chartState.stock.upper,chartState.stock.close,chartState.stock.openTimes,chartState.data.intradayUpper]')),[11.1,11.1,2,11.1]);
  assert.match(run('minuteCaption()'),/今日盘中实时分时（2026-12-09）/);
});

test('watch archive drilldown uses the selected historical day; latest pool opens its monitoring day', () => {
  const {run,env} = load('overview.js');
  env.wb={page:'watch'};
  env.state={limitLive:false};
  env.served=true;
  env.stock={symbol:'sh600000',code:'600000',tags:[]};
  const session=(date,targetDate)=>({date,stocks:[],observation:{stocks:[env.stock],targetDate}});
  env.data=[session('2026-12-09','2026-12-10'),session('2026-12-07','2026-12-08')];
  let day;
  env.openStockDetail=(_s,_d,requestDay)=>{day=requestDay;};
  run('detail(stock.symbol,undefined,data[1])');
  assert.equal(day,'2026-12-07');
  run('detail(stock.symbol,undefined,data[0])');
  assert.equal(day,'2026-12-10');
});

test('live minute refresh repaints the selected K period, recalculates MA and removes obsolete live flags',async()=>{
  const {run,$,env,timers}=load('stock-dialog.js','stock-chart.js');
  $('detail').open=true;
  const today='2026-12-10';
  const rows=[1,2,3,4,5].map(n=>['2026-12-0'+n,10,10,10,10,100]);
  env.oldRows=rows;
  run(`chartState.stock={symbol:'sz002642'};chartState.data={week:oldRows,day:oldRows,year:oldRows,
    adjustment:'2',movingAverages:{week:{'5':[1,1,1,1,1]}}};chartState.period='week';
    chartState.detailVersion=3;showChartRange=()=>{};paintMarketChart=()=>{};canvas.classList={toggle(){}};
    chartAverages();scheduleMinuteRefresh(chartState.stock,'2026-12-10',3)`);
  let url;
  env.fetch=async path=>{url=new URL('http://local'+path);return {ok:true,json:async()=>({
    day:[...rows,[today,12,12,12,12,40]],week:[...rows.slice(0,4),[today,10,12,10,12,140]],
    adjustment:'2',movingAverages:null,klineLive:true,chartDay:today,intradayDay:today,
    intraday:[['1130',12,11,40]],intradayRefresh:true})};};
  await timers.shift().call();
  assert.equal(url.searchParams.get('klines'),'1');
  assert.equal(run("chartAverages()['5'].at(-1)"),10.4);
  assert.match($('chart-note').textContent,/含今日盘中动态 K 线（未收盘）.*历史段为 BaoStock 前复权/);
  env.fetch=async()=>({ok:true,json:async()=>({day:rows,week:rows,year:rows,klineLive:false,
    klineLiveSkipped:'今日除权待盘后复权',intraday:[['1130',8,8,100]],intradayDay:today,intradayRefresh:false})});
  await timers.shift().call();
  assert.match($('chart-note').textContent,/今日除权待盘后复权/);
  assert.doesNotMatch($('chart-note').textContent,/含今日盘中动态/);
  assert.equal(run("chartAverages()['5'].at(-1)"),10);
});

test('discovery previews the configured number of directions and can prefill a remaining one without saving', () => {
  const host={dataset:{},querySelector:()=>({open:true})};
  const {env,run}=load({'watch-directions':host},'directions.js');
  const proposals=['光互联','运输设备','检测'].map((name,i)=>({name,kind:'concept',memberCount:i+1,change:2,excess:1,
    volumeRatio:1.5,limitCount:i,historyDays:2,priorPositiveDays:1,keywords:[],symbols:['600000']}));
  env.report={day:'2026-12-10',status:'READY',previewLimit:1,proposals};
  run('showWatchDirections({directionDiscovery:report})');
  assert.match(host.innerHTML,/查看其余 2 个方向/);
  assert.doesNotMatch(host.innerHTML,/预填产业簇/);
  env.served=true;
  run('showWatchDirections({directionDiscovery:report})');
  assert.match(host.innerHTML,/<details class="direction-more" open>/);
  host.onclick({target:{closest:()=>({dataset:{directionIndex:'2'}})}});
  assert.equal(env.location.hash,'#settings');
  assert.equal(run('pendingDirectionDraft.proposal.name'),'检测');
});

test('prefilling a discovered cluster opens a draft with its uncovered codes and sends only a preview',async()=>{
  const calls=[];
  const {run,$,env,timers}=extensionHarness(async(route,body)=>{
    if(body)calls.push(body.action);
    if(route==='/system-health')return {radar:{},sprite:{},catalyst:{},feishu:{group:{}},storage:{tables:{}}};
    return {clusters:[],stocks:[],preview:{matched:1}};
  });
  $('ops-name').focus=()=>{};
  env.research={draft:{proposal:{name:'先进检测',keywords:[],symbols:['600000']},day:'2026-12-10'},render(){}};
  await run("mount('settings',findElement,String,api,undefined,research)");
  assert.equal($('ops-name').value,'先进检测');
  assert.equal($('ops-symbols').value,'600000');
  assert.equal($('ops-words').value,'');
  assert.deepEqual(calls,[]);
  await timers.pop().call();
  assert.deepEqual(calls,['preview']);
});

test('US research retains existing sector cards, renders configured A-share mappings and missing macro values', () => {
  const {run,$,env}=load('catalyst.js');
  env.context={session:'已收盘交易日',style:'UNKNOWN',groups:[{name:'海外电网',available:1,total:2,
    change:null,status:'MISSING',aShareTopics:['电源设备']}],macro:[{name:'美债收益率',status:'MISSING'}]};
  env.original={title:'原板块卡',session:'当日',provider:'腾讯',change:1,relative:1};
  run('paintResearch({usLandscape:context,usSectors:[original]})');
  assert.match($('catalyst-us-sectors').innerHTML,/原板块卡.*海外电网.*数据不足.*电源设备/);
  assert.match(run('landscapeMacro(context)'),/待确认.*美债收益率.*缺数据/);
  run('context.groups.push({...context.groups[0],name:"动态新增组"});paintResearch({usLandscape:context})');
  assert.match($('catalyst-us-sectors').innerHTML,/动态新增组/);
});

test('curated filter counts actual baskets and shows version, roles and business nodes even without market coverage',()=>{
  const {run,$,env}=load('watch.js');
  const member={code:'600001',name:'样例股份',role:'core',roleLabel:'核心',node:'optical_module',nodeLabel:'光模块'};
  const research={key:'curated:optics',name:'光产业链',researchOnly:true,covered:0,state:'UNKNOWN',
    members:[],registryMembers:[member],membersVersion:'2026-01-16',history:[],coverageNote:'有效历史样本不足'};
  const standard={key:'industry:光学',name:'光学',state:'观察',members:[],history:[]};
  env.session={date:'2026-01-20',clusterRotation:{dates:[],clusters:[standard,research]}};
  env.selected=()=>env.session;
  $('rotation-panel').open=true;
  run('renderRotation(selected())');
  $('rotation-filters').listeners.click({target:{closest:()=>({dataset:{rotationMode:'精选产业篮子'}})}});
  const count=env.session.clusterRotation.clusters.filter(r=>r.researchOnly).length;
  assert.ok($('rotation-filters').innerHTML.includes('精选产业篮子 ('+count+')'));
  assert.match($('rotation-members').innerHTML,/有效历史样本不足.*研究成分 1 只.*2026-01-16.*样例股份.*核心.*光模块/s);
  assert.doesNotMatch($('rotation-matrix').innerHTML,/industry:光学/);
});

test('a landscape-only preview keeps domestic candidates visibly pending', () => {
  const {run}=load('catalyst.js');
  assert.match(run('catalystEmpty({usLandscapeReady:true,draftReady:false})'),/国内催化候选仍待预扫/);
  assert.doesNotMatch(run('catalystEmpty({usLandscapeReady:false})'),/隔夜行情已采集/);
  assert.match(run("catalystEmpty({usLandscapeReady:true,draftReady:true,collection:{state:'ok'}})"),/暂无符合条件的催化标的/);
});

function privateLedgerHarness(resource,report) {
  const calls=[], fields=new Map(), fixture=load();
  const {env,$,run}=fixture;
  const field=name=>{
    if(!fields.has(name))fields.set(name,{value:'',dataset:{}});
    return fields.get(name);
  };
  $('judgments-form').elements=$('trade-outcomes-form').elements={namedItem:field};
  field('scope').value='market';field('rule').value='direction';
  env.FormData=class {entries(){return [...fields].map(([k,v])=>[k,v.value]);}[Symbol.iterator](){return this.entries()[Symbol.iterator]();}};
  env.crypto={randomUUID:()=>'8c857d76-8371-46ed-a605-63546cc11e34'};
  env.window.confirm=()=>true;
  env.api=async(route,body,timeout,method)=>{
    calls.push({route,body:body&&JSON.parse(JSON.stringify(body)),method});
    return report;
  };
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/ledgers.js'),'utf8').replace('export async function','async function'));
  return {...fixture,calls,field,open:()=>run("showLedger('"+resource+"',$,esc,api)")};
}

test('private sales ledger loads on expansion and renders actual horizons, denominators and unavailable outcomes',async()=>{
  const horizon=[2,7];
  const report={horizons:horizon,asOf:'2026-12-10',neutralBandPct:1,minSamples:3,rows:[{id:7,day:'2026-12-08',code:'600000',
    name:'样例',basis:'exit_price',referencePrice:10,exitReason:'复盘',results:{2:{status:'avoided',returnPct:-4,day:'2026-12-10'},7:{status:'unknown'}}}],
    summary:{2:{n:1,avoided:1,opportunity:0,neutral:0,meanReturn:-4,pending:0,unknown:0},7:{n:0,avoided:0,opportunity:0,neutral:0,meanReturn:null,pending:0,unknown:1}}};
  const {calls,$,open,field}=privateLedgerHarness('trade-outcomes',report);
  assert.equal(calls.length,0);
  await open();
  const table=$('trade-outcomes-tables').innerHTML;
  for(const n of horizon)assert.ok(table.includes('T+'+n));
  assert.doesNotMatch(table,/T\+5/);
  assert.match(table,/已结算 n.*样本较少.*100.00%/s);
  assert.match(table,/规避回撤.*实际卖价.*-4.00%.*行情不足/s);
  field('exit_price').value='10.25';field('code').value='600000';
  await $('trade-outcomes-form').onsubmit({preventDefault(){}});
  assert.equal(calls.at(-1).body.exit_price,10.25);
  assert.ok(calls.at(-1).body.request_id);
  await $('trade-outcomes-tables').onclick({target:{closest:()=>({dataset:{delete:'7'}})}});
  assert.deepEqual(calls.at(-1),{route:'/trade-outcomes?id=7',method:'DELETE',body:undefined});
});

test('judgment presets accept a typed horizon, distinguish custom standards and show per-author settled n',async()=>{
  const s={n:1,hitRate:100,hit:1,miss:0,neutral:0,sameDayN:1,backfilledN:0,sameDayHitRate:100};
  const report={timeframes:[2,8],asOf:'2026-12-10',bandPct:1,minSamples:4,marketTarget:'sz399001',
    sectorTargets:[{name:'设备',key:'concept:设备'}],summary:{user:s,ai:{...s,n:0,hit:0,hitRate:null,sameDayN:0,sameDayHitRate:null}},rows:[]};
  const {calls,$,open,field}=privateLedgerHarness('judgments',report);
  await open();
  assert.match($('judgments-content').innerHTML,/list="judgment-timeframes".*任意正整数/);
  assert.match($('judgments-tables').innerHTML,/个人.*100.00%.*AI/s);
  assert.equal(field('target').value,'sz399001');
  field('scope').value='sector';$('judgments-form').onchange();
  assert.equal(field('target').readOnly,false);
  assert.match($('judgment-targets').innerHTML,/concept:设备/);
  field('target').value='concept:设备';field('timeframe_days').value='37';
  field('rule').value='text';$('judgments-form').onchange();
  assert.equal(field('criteria').required,true);
  field('criteria').value='下周订单公告确认';field('reasoning').value='人工跟踪';
  await $('judgments-form').onsubmit({preventDefault(){}});
  assert.equal(calls.at(-1).body.timeframe_days,'37');
  assert.equal(calls.at(-1).body.criteria,'下周订单公告确认');
  assert.equal(field('reasoning').value,'');
});

test('recording an optional holding sale preserves input on failure and refreshes the open ledger after success',async()=>{
  const {run,$,env}=load(), calls=[];
  const h={symbol:'sz000001',name:'测试股票',code:'000001'};
  let fail=true,updates=0;
  env.api=async(route,body)=>{
    if(!body)return {stocks:[h]};
    calls.push(JSON.parse(JSON.stringify(body)));
    if(fail)throw Error('交易日无效');
    return {stocks:[]};
  };
  let nonce=0;
  env.crypto={randomUUID:()=>'sale-'+ ++nonce};
  env.updated=()=>{updates++;};
  $('holding-exit-form').reset=()=>{};$('holding-exit-price').focus=()=>{};
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/holdings.js'),'utf8').replace('export function','function'));
  await run('mountHoldings($,esc,api,()=>({}),null,updated)()');
  await $('holding-list').onclick({target:{closest:()=>({dataset:{recordExit:'000001'}})}});
  assert.equal($('holding-exit-form').hidden,false);
  $('holding-exit-price').value='10.3';$('holding-exit-reason').value='按计划退出';$('holding-exit-day').value='2026-12-10';
  await $('holding-exit-form').onsubmit({preventDefault(){}});
  assert.equal($('holding-exit-form').hidden,false);assert.equal(updates,0);
  assert.equal($('holding-exit-reason').value,'按计划退出');
  fail=false;
  await $('holding-exit-form').onsubmit({preventDefault(){}});
  assert.deepEqual(calls.at(-1),{action:'remove',code:'000001',exit_day:'2026-12-10',exit_price:10.3,exit_reason:'按计划退出',request_id:'sale-1'});
  assert.deepEqual(calls[0],calls[1]);
  assert.equal(updates,1);assert.equal($('holding-exit-form').hidden,true);
});

test('qualification cards show measured breadth, a genuine zero and missing flow separately; search preserves downgrade evidence',()=>{
  const {$,run,env}=load();
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/qualification.js'),'utf8').replace('export function','function'));
  const card={key:'a', name:'算力样例',level:'研究登记',statusLevel:'WATCH',status:'UNKNOWN',coreCount:3,membersVersion:'样例版本',
    levels:[{label:'WATCH',status:'UNKNOWN'}],items:[
      {key:'maBreadth',label:'均线广度',value:66.67,unit:'%',status:'PASS',rule:'有效核心成员'},
      {key:'maBias',label:'均线乖离',value:0,unit:'%',status:'FAIL',reason:'实测零偏离'},
      {key:'flowStreak',label:'连续流入',value:null,unit:'天',status:'UNKNOWN',reason:'资金档缺失'}]};
  env.frame={day:'样例交易日',version:'v-test',exitHints:{corePct:60,tradingPct:40},
    cards:[card,{...card,key:'b',name:'散热样例',downgrade:{from:'82',to:'73',reasons:['广度未达标']}}]};
  run('showQualifications(frame,$,esc)');
  const html=$('qualification-results').innerHTML;
  assert.match(html,/均线广度 <b>66.67%/);assert.match(html,/均线乖离 <b>0%/);
  assert.match(html,/未取得/);assert.match(html,/UNKNOWN · 证据不足/);
  assert.match(html,/实测零偏离/);assert.match(html,/降级复核 · 82 → 73.*广度未达标/s);
  assert.match($('qualification-meta').textContent,/v-test.*60%.*40%/);
  $('qualification-search').value='散热';$('qualification-search').oninput();
  assert.doesNotMatch($('qualification-results').innerHTML,/算力样例/);
  assert.match($('qualification-results').innerHTML,/散热样例/);
});

test('qualification view loads only on demand and an older archive cannot replace current evidence',async()=>{
  const {$,env,run}=load('watch.js');
  const pending=[],seen=[];
  env.served=true;env.session={date:'2026-07-03'};env.selected=()=>env.session;
  env.fakeView={showQualifications:report=>seen.push(report.day)};
  env.workbenchRequest=route=>new Promise(resolve=>pending.push({route,resolve}));
  run('qualificationModule=Promise.resolve(fakeView)');
  $('rotation-panel').open=true;
  run('renderRotation(session)');
  assert.equal(pending.length,0);
  $('qualification-switch').listeners.click({target:{closest:()=>({dataset:{rotationView:'qualification'}})}});
  assert.equal($('rotation-standard-view').hidden,true);
  assert.equal(pending[0].route,'/qualification?day=2026-07-03');
  env.session={date:'2026-07-06'};
  const latest=run('renderQualification(session)');
  pending[1].resolve({day:env.session.date});await latest;
  pending[0].resolve({day:'2026-07-03'});await Promise.resolve();await Promise.resolve();
  assert.deepEqual(seen,['2026-07-06']);
  $('qualification-switch').listeners.click({target:{closest:()=>({dataset:{rotationView:'matrix'}})}});
  assert.equal($('qualification-view').hidden,true);
});

test('qualification evidence tables are scrollable with semantic badges and display sourced observations',()=>{
  const {$,env,run}=load();
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/qualification.js'),'utf8').replace('export function','function'));
  env.report={day:'样例日',version:'v',manualLevels:['研究确立'],cards:[
    {key:'curated:x',name:'资格样例',level:'WATCH',status:'UNKNOWN',items:[],levels:[],confirmedLevel:'研究确立'}],
    observation:{day:'样例日',snapshotId:'已采集',source:'盘后采集',members:0,memberTarget:9,families:2,indices:{sz399006:1201.5},cycle:'常规震荡',warnings:['部分来源待核验']}};
  run('showQualifications(report,$,esc)');
  assert.match($('qualification-results').innerHTML,/class="overflow qual-table" tabindex="0"[^>]+资格核验明细/);
  assert.match($('qualification-results').innerHTML,/研究确立.*撤销确认/s);
  assert.match($('qualification-observation').innerHTML,/成员资金 0 \/ 9 只.*sz399006.*常规震荡/);
  const css=fs.readFileSync(path.join(__dirname,'../web/styles/panels.css'),'utf8');
  for(const [state,color] of Object.entries({PASS:'green',FAIL:'red',UNKNOWN:'quiet'}))
    assert.ok(css.includes('.qual-status[data-state='+state+'] {color:var(--'+color+')'));
});

test('qualification collection waits for completion and dated confirmations are explicit, reversible and dismiss stale responses',async()=>{
  const {$,env,run,timers}=load();
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/qualification.js'),'utf8').replace('export function','function'));
  const day='样例日', key='curated:示例', level='本测试的自定义等级';
  env.report={day,canCollect:true,manualLevels:[level],cards:[{key,name:'样例',level:'观察',items:[],levels:[]}]};
  let collection='idle',current=true,reloads=0, staleResolve;
  const calls=[];
  env.actions={current:()=>current,reload:()=>{reloads++;},request:async(path,body)=>{
    calls.push([path,body && JSON.parse(JSON.stringify(body))]);
    if (path==='/qualification-collect') {
      if(body)collection='running';
      return {day,state:collection,message:'采集 '+collection};
    }
    if (!current) throw Error('无效请求');
    if (staleResolve===null) return new Promise(resolve=>{staleResolve=resolve;});
    return {...env.report,cards:env.report.cards.map(card=>({...card,confirmedLevel:body.action==='confirm'?level:null}))};
  }};
  run('showQualifications(report,$,esc,actions)');
  await $('qualification-collect').onclick();
  assert.deepEqual(calls.at(-1),['/qualification-collect',{day}]);
  assert.equal($('qualification-collect').disabled,true);
  collection='done';await timers.at(-1).call();
  assert.equal(reloads,1);
  const form={elements:{level:{value:level}},dataset:{qualKey:key},querySelectorAll:()=>[]};
  const submit=value=>$('qualification-results').onsubmit({target:{closest:()=>form},preventDefault(){},submitter:{value}});
  await submit('');
  assert.deepEqual(calls.at(-1),['/qualification-confirm',{day,key,action:'confirm',level}]);
  assert.match($('qualification-results').innerHTML,/撤销确认/);
  await submit('revoke');
  assert.deepEqual(calls.at(-1),['/qualification-confirm',{day,key,action:'revoke'}]);
  assert.doesNotMatch($('qualification-results').innerHTML,/撤销确认/);
  staleResolve=null;const pending=submit('');current=false;
  staleResolve({...env.report,cards:[]});await pending;
  assert.match($('qualification-results').innerHTML,/样例/);
  const count=calls.length;
  run('showQualifications({...report,canCollect:false},$,esc,actions)');
  assert.equal($('qualification-collect').disabled,true);
  assert.equal(calls.length,count);
});

test('seat report preserves complete net amounts inside a keyboard-scrollable table and explains anonymous history',()=>{
  const {$,run,env}=load('review.js','stock-dialog.js');
  env.money=n=>n==null?'—':new Intl.NumberFormat('zh-CN').format(n)+' 万';
  run("renderSeatDetails({listed:true,seatReports:[{reason:'异动',seats:[{name:'测试营业部',buy:9900,sell:20,net:9939.28}]}]})");
  assert.match($('detail-feed').innerHTML,/class="overflow seat-detail-scroll" tabindex="0".*<th>净额<\/th>.*9,939\.28 万/s);
  assert.doesNotMatch(run("catalogueSeatLink({key:'x',name:'机构专用',kind:'institution',count:0})"),/<button|data-seat-key/);
  assert.match(run("catalogueSeatLink({key:'x',name:'机构专用',kind:'institution',count:2})"),/data-seat-key="x".*查看匿名汇总披露/);
});

test('archive reason tab links the ladder and detail table, distinguishes uncovered names, and shows actual concept lookback days',()=>{
  const {run,$,env}=load('overview.js');
  env.state={group:'',kind:'concept',level:0};env.expanded=new Set();env.levelName=n=>n+'板';env.rowLevel=s=>s.streak+'板';
  env.pending='待归档';env.served=false;env.openStockDetail=(...args)=>{env.opened=args;};
  const reason={name:'样例一',symbol:'sh600111',date:'2026-06-18',streak:2,boardType:'换手',tags:['样例主题'],summary:'摘要证据',source:'扶摇',capturedAt:'归档时刻',reasonStatus:'ok'};
  env.frame={date:'2026-06-19',issues:[],stocks:[{...reason,groups:['concept:样例'],code:'600111'}, {...reason,name:'样例二',symbol:'sh600112',groups:[],code:'600112'}],
    groups:[{kind:'concept',key:'concept:样例',name:'样例',count:1,effective:1}],
    limitReasons:{lookback:7,covered:1,total:2,missing:1,bySymbol:{sh600111:reason,sh600112:{reasonStatus:'missing',tags:[]}},history:[reason],
    conceptHistory:{'concept:样例':[0]},groups:[{name:'样例主题',key:'reason:样例主题',count:1,effective:1,height:2,leader:{name:'样例一'},boardTypes:{换手:1}}]}};
  env.selected=()=>env.frame;
  const click=dataset=>$('main').listeners.click({target:{closest:()=>({dataset,closest:()=>null})}});
  click({group:'concept:样例'});
  assert.match($('reason-lookback').innerHTML,/近 7 个归档交易日.*2026-06-18.*摘要证据.*扶摇/s);
  click({stock:'sh600111',reasonDay:reason.date});assert.equal(env.opened[2],reason.date);
  click({kind:'reason'});click({group:'reason:样例主题'});
  assert.match($('boards').innerHTML,/reason:样例主题/);
  for(const id of ['ladder-list','stock-rows']){
    assert.match($(id).innerHTML,/样例一/);assert.doesNotMatch($(id).innerHTML,/样例二/);
  }
  click({group:'status:missing'});
  assert.match($('stock-rows').innerHTML,/样例二/);assert.doesNotMatch($('stock-rows').innerHTML,/样例一/);
});

test('board dossier narrows by dimension and theme, selects a floor-only stock, and falls back to dated archive timing',()=>{
  const {run,$,env}=load('overview.js');env.state={};env.openStockDetail=stock=>{env.opened=stock;};
  const floor={symbol:'sz000591',name:'撬板样例',tags:['研究方向'],sectors:['金属'],state:'撬板转强',unsealAmount:1198,rebound:3};
  const base={day:'交易日甲',headline:{label:'轮动切换',basis:'本地证据',tone:'watch'},stages:[],floors:[floor],broken:[],resealed:[],
    flow:{missing:true},ladder:{total:4,levels:[],highest:3,promotionRate:null},timelineSource:'由收盘归档回算，无盘中秒级实录',
    timeline:[{symbol:'sz000591',name:'撬板样例',time:'10:17:00',kind:'放量撬板',dimension:'floor',tags:floor.tags}]};
  env.frame={date:base.day,stocks:[],boardReview:base};env.selected=()=>env.frame;
  const pick=dimension=>$('board-dimension').listeners.click({target:{closest:()=>({dataset:{boardDimension:dimension}})}});
  run('renderBoardReview(frame)');assert.match($('board-kpis').innerHTML,/晋级率待核/);
  assert.match($('board-review-body').innerHTML,/无盘中秒级实录/);
  pick('floor');$('board-theme').value='研究方向';$('board-theme').listeners.change();
  assert.match($('board-review-body').innerHTML,/data-stock="sz000591".*撬板转强/s);
  assert.doesNotMatch($('board-review-body').innerHTML,/行业资金观测暂缺|封板与晋级/);
  assert.equal(run("detail('sz000591')"),true);assert.equal(env.opened.name,'撬板样例');
  pick('flow');assert.match($('board-review-body').innerHTML,/当日行业资金观测暂缺/);
});

test('board review shows the archived KPI denominators and the complete filtered lists on demand',()=>{
  const {run,$,env}=load('board-review.js');env.state={};
  env.cleanIndustry=run(fs.readFileSync(path.join(__dirname,'../web/scripts/core.js'),'utf8').match(/const cleanIndustry = (.*);/)[1]);
  const stock=(n)=>({symbol:'sh'+String(601000+n),name:'股票'+n,tags:['制造'],sectors:['C15饮料制造'],
    firstSeal:'09:31:09',openTime:'10:12:23',resealTime:'10:26:18',change:n===0?-2:5});
  const stocks=Array.from({length:9},(_,i)=>stock(i));
  const raw='C15饮料制造';
  const report={day:'样本日',headline:{label:'主线强化',basis:raw+' · 来自归档'},
    coverage:{broken:0,resealed:stocks.length,floors:1},ladder:{total:27,highest:4,sealRate:.72},
    stats:{page_boards:[{board_level:'two',promotion_rate:.33}]},broken:[],resealed:stocks,
    floors:[{...stock(0),unsealTime:'11:28:03',unsealAmount:200,rebound:3.8,state:'撬板收盘'}],
    stages:[{name:raw,label:'分歧退潮',basis:raw,tone:'weak'}],
    flow:{source:'EASTMONEY',inflows:[{name:raw,net:12000}],outflows:[{name:'行业乙',net:-3000}]},
    timeline:['封板','开板','回封','放量撬板'].map((kind,i)=>({...stock(i),kind,time:'11:00:03',dimension:['seal','break','break','floor'][i]}))};
  env.frame={boardReview:report,stocks:[]};env.selected=()=>env.frame;
  run('renderBoardReview(frame)');
  const html=$('board-review-body').innerHTML, kpis=$('board-kpis').innerHTML;
  assert.match(kpis,/72.0%/);assert.match(kpis,/二板 <b>33.0%/);assert.doesNotMatch(kpis,/晋级率待核/);
  assert.match(kpis,/炸板未回封<\/span><strong>0/);
  assert(html.indexOf('data-board-card="resealed"')<html.indexOf('data-board-card="broken"'));
  const resealed=html.slice(html.indexOf('data-board-card="resealed"'),html.indexOf('data-board-card="broken"'));
  assert.equal((resealed.match(/data-preview-extra hidden/g)||[]).length,3);
  assert.match(resealed,/展开全部 9 只/);assert.match(resealed,/09:31<\/time> 封.*10:12<\/time> 炸.*10:26<\/time> 回/s);
  assert.match(resealed,/class="down">-2/);assert.match(resealed,/class="up">5/);
  assert.match(html,/class="dossier-floor-moves".*反弹 <b class="up">3.8.*收盘 <b class="down">-2/s);
  assert.equal((html.match(/东方财富/g)||[]).length,2);
  assert.match(html,/data-event="seal".*data-event="break".*data-event="reseal".*data-event="floor"/s);
  assert.match($('board-theme').innerHTML,/<option value="C15饮料制造">饮料制造<\/option>/);
  assert.doesNotMatch($('board-review-heading').textContent,/C15/);
  $('board-theme').value=raw;$('board-theme').listeners.change();
  assert.match($('board-review-body').innerHTML,/data-board-card="resealed".*展开全部 9 只/s);
  const extra=[{hidden:true},{hidden:true}], list=$('board-list-resealed');
  list.querySelectorAll=()=>extra;
  const button=new Element('BUTTON');button.setAttribute('aria-controls','board-list-resealed');
  Object.defineProperty(button,'dataset',{value:{showAll:'展开全部 9 只'}});
  const toggle=()=>$('board-review-body').listeners.click({target:{closest:()=>button}});
  toggle();assert(extra.every(el=>!el.hidden));assert.equal(button.getAttribute('aria-expanded'),'true');assert.equal(button.textContent,'收起');
  toggle();assert(extra.every(el=>el.hidden));assert.equal(button.textContent,'展开全部 9 只');
});

test('watch reason counts intersect role and sector, distinguish missing from no recent limit and echo the market stage',()=>{
  const {run,$,env}=load('watch.js');
  env.lhbBadges=()=>'';
  const stocks=[['A','核心','ok',['制造']],['B','核心','missing',[]],['C','跟踪','no_recent_limit',[]]]
    .map(([name,primaryRole,status,tags],i)=>({name,code:String(i),symbol:'sz'+String(i),primaryRole,tags:[{sector:'concept:样例'}],
      reasonOverlay:{tags,status,summary:'当日简析',source:'扶摇'},themeStage:{label:'主线强化',basis:'样例依据',tone:'strong'}}));
  env.cleanIndustry=name=>name.replace(/^[A-Z]\d{2}/,'');
  env.pool={stocks,sectors:[]};env.frame={limitReasons:{lookback:7},boardReview:{headline:{label:'轮动切换',basis:'C15酒业 · 来自归档结论'}}};
  run("watchRole='核心';watchSector='concept:样例';renderWatchReasons(frame,pool,pool.stocks.filter(stock=>hasWatchRole(stock,watchRole)))");
  assert.match($('watch-reasons').innerHTML,/原因缺档<\/span><small>1 只/);assert.match($('watch-reasons').innerHTML,/近 7 日未涨停<\/span><small>0 只/);
  assert.match($('watch-theme-stage').textContent,/轮动切换.*酒业 · 来自归档结论/);assert.doesNotMatch($('watch-theme-stage').textContent,/C15/);
  run("watchReason='reason:制造';renderWatchRows(pool)");assert.match($('watch-rows').innerHTML,/主线强化.*制造.*当日简析/s);assert.doesNotMatch($('watch-rows').innerHTML,/>B /);
  run("watchReason='status:missing';renderWatchRows(pool)");assert.match($('watch-rows').innerHTML,/>B /);
});

test('watch long-tail reasons stay reachable and the selected singleton survives collapsing',()=>{
  const {run,$,env}=load('watch.js');
  const stocks=Array.from({length:8},(_,i)=>({name:'股票'+i,code:String(i),symbol:'code'+i,tags:[],
    reasonOverlay:{tags:[i%2?'共振乙':'共振甲','独苗'+i],status:'ok'}}));
  env.pool={stocks,sectors:[]};env.frame={observation:env.pool,limitReasons:{lookback:9}};
  env.selected=()=>env.frame;
  run('renderWatchReasons(frame,pool,pool.stocks)');
  let html=$('watch-reasons').innerHTML;
  assert.match(html,/共振甲/);assert.match(html,/更多原因 \(8\)/);assert.doesNotMatch(html,/独苗/);
  assert.match(html,/原因缺档.*近 9 日未涨停/s);
  $('watch-reasons').querySelector=()=>null;
  $('watch-reasons').listeners.click({target:{closest:()=>({hasAttribute:()=>true})}});
  assert.match($('watch-reasons').innerHTML,/独苗6/);
  run("watchReason='reason:独苗6';watchReasonsExpanded=false;renderWatchReasons(frame,pool,pool.stocks)");
  html=$('watch-reasons').innerHTML;
  assert.match(html,/data-watch-reason="reason:独苗6" aria-pressed="true"/);
  assert.doesNotMatch(html,/独苗7/);
  $('watch-search').value='股票2';run("watchReason='';renderWatchReasons(frame,pool,pool.stocks)");
  assert.match($('watch-reasons').innerHTML,/独苗2/);
  assert.doesNotMatch($('watch-reasons').innerHTML,/共振乙/);
});

test('watch grouping counts distinct stocks and only real explanations expand',()=>{
  const {run,$,env}=load('watch.js');
  const rows=[['a','ok',['消费','白酒'],'实录简析'],['b','ok',['消费']],['c','missing',[]],['d','no_recent_limit',[]]];
  const stocks=rows.map(([name,status,tags,summary])=>({name,code:name,symbol:name,tags:[],primaryRole:'前排连板',
    reasonOverlay:{tags,status,summary},themeStage:{label:'待核',tone:'neutral',basis:'资料待核'}}));
  env.pool={stocks,sectors:[]};env.lhbBadges=()=>'';
  $('watch-sort').value='reason';
  run('renderWatchRows(pool,undefined,12)');
  const html=$('watch-rows').innerHTML;
  assert.match(html,/消费 · 2 只/);assert.match(html,/原因缺档 · 1 只/);assert.match(html,/近 12 日未涨停 · 1 只/);
  assert.equal((html.match(/class="watch-reason-divider"/g)||[]).length,3);
  assert.equal((html.match(/class="watch-stock-row"/g)||[]).length,4);
  assert.equal((html.match(/<details class="row-reason"/g)||[]).length,1);
  assert.match(html,/class="watch-stage-quiet"/);
  assert.doesNotMatch(html,/class="signal-badge"/);
  stocks[2].reasonOverlay.manualNotes=[{reason:'本地核验'}]; env.served=true;
  run("watchReason='status:missing';renderWatchRows(pool,undefined,12)");
  assert.match($('watch-rows').innerHTML,/原因缺档 · 1 只.*<details.*本地核验/s);
  run("watchReason='';renderWatchRows(pool,undefined,null)");
  assert.match($('watch-rows').innerHTML,/近期未涨停 · 1 只/);
});

function reasonDisclosureFixture(day,symbol,summary) {
  const body=new Element('P',summary), status=new Element('SMALL'), retry=new Element('BUTTON');
  const detail={dataset:{reasonDay:day,reasonSymbol:symbol},open:true,isConnected:true,
    querySelector:selector=>({'[data-reason-body]':body,'[data-reason-status]':status,'[data-reason-retry]':retry})[selector]};
  return {detail,body,status,retry};
}

test('watch loads full evidence on expansion for its actual limit day, replaces the summary and reuses the open row',async()=>{
  const {run,$,env}=load('watch.js');
  const day='2026-12-10',symbol='sh601579',summary='摘要前缀';
  env.selected=()=>({date:'2026-12-11'});env.served=true;
  env.stock={symbol,reasonOverlay:{status:'ok',recentLimitDay:day,tags:['白酒'],summary,source:'扶摇'}};
  const {detail,body,retry,status}=reasonDisclosureFixture(day,symbol,summary);
  const text=summary+'。'+'保留正文。'.repeat(80)+'\n\n第二段 <script>作为普通文本显示</script>。';
  const calls=[];let finish;
  env.workbenchRequest=route=>{calls.push(route);return new Promise(resolve=>{finish=resolve})};
  const html=run('watchReasonDisclosure(stock,5)');
  assert.match(html,/data-reason-day="2026-12-10" data-reason-symbol="sh601579"/);
  assert.equal(calls.length,0);
  detail.open=false;
  const toggle=()=>$('watch-rows').listeners.toggle({target:detail});
  await toggle();assert.equal(calls.length,0);
  detail.open=true;const waiting=toggle();await toggle();
  assert.deepEqual(calls,['/reason-text?day=2026-12-10&symbol=sh601579']);
  assert.equal(body.textContent,summary);assert.match(status.textContent,/正在读取/);
  finish({day,symbol,status:'ok',body:text,summary});await waiting;
  assert.equal(body.textContent,text);assert.equal(body.innerHTML,undefined);
  assert.match(status.textContent,/全文/);assert.equal(retry.hidden,true);
  detail.open=false;await toggle();detail.open=true;await toggle();assert.equal(calls.length,1);
});

test('watch evidence preserves the summary on a failed or missing body, supports retry and ignores detached responses',async()=>{
  const {$,env}=load('watch.js');env.served=true;
  const day='2026-12-09',symbol='sh601579',summary='短摘要';
  const {detail,body,retry,status}=reasonDisclosureFixture(day,symbol,summary);
  const toggle=()=>$('watch-rows').listeners.toggle({target:detail});
  const clickRetry=()=>$('watch-rows').listeners.click({target:{closest:s=>s==='[data-reason-retry]'?retry:detail}});
  env.workbenchRequest=async()=>{throw Error('timeout')};await toggle();
  assert.equal(body.textContent,summary);assert.match(status.textContent,/失败/);assert.equal(retry.hidden,false);
  env.workbenchRequest=async()=>({day,symbol,status:'missing',body:null,summary:'归档简析'});
  await clickRetry();assert.equal(body.textContent,'归档简析');assert.match(status.textContent,/全文暂缺/);
  let finish;env.workbenchRequest=()=>new Promise(resolve=>{finish=resolve});
  const stale=clickRetry();detail.isConnected=false;finish({day,symbol,status:'ok',body:'已切换交易日'});await stale;
  assert.equal(body.textContent,'归档简析');
});

test('online watch rows with only official tags stay plain and never request full text',async()=>{
  const {run,$,env}=load('watch.js');let calls=0;
  env.served=true;env.workbenchRequest=async()=>{calls++};
  env.stock={symbol:'sh601579',reasonOverlay:{status:'ok',recentLimitDay:'2026-12-10',tags:['白酒'],summary:'  '}};
  const html=run('watchReasonDisclosure(stock,5)');
  assert.match(html,/白酒/);assert.doesNotMatch(html,/<details|data-reason-day|data-reason-retry/);
  env.stock.reasonOverlay.manualNotes=[{reason:'人工核验'}];
  const noteOnly=run('watchReasonDisclosure(stock,5)');
  assert.match(noteOnly,/<details.*人工核验/s);assert.doesNotMatch(noteOnly,/data-reason-day|data-reason-retry/);
  await $('watch-rows').listeners.toggle({target:{open:true,dataset:{}}});assert.equal(calls,0);
});

test('exported watch rows label the offline summary, expose no private notes and make no full-text request',async()=>{
  const {run,$,env}=load('watch.js');let calls=0;
  env.workbenchRequest=async()=>{calls++};
  env.stock={symbol:'sh601579',reasonOverlay:{status:'ok',recentLimitDay:'2026-12-10',summary:'公开摘要',manualNotes:[{summary:'私人笔记'}]}};
  const html=run('watchReasonDisclosure(stock,5)');
  assert.match(html,/离线摘要/);assert.equal((html.match(/公开摘要/g)||[]).length,1);
  assert.doesNotMatch(html,/data-reason-day|data-reason-retry|私人笔记/);
  const {detail}=reasonDisclosureFixture('2026-12-10','sh601579','公开摘要');
  await $('watch-rows').listeners.toggle({target:detail});assert.equal(calls,0);
});

test('Fuyao settings keep credentials out of DOM status and pass the configured lookback to the collector',async()=>{
  const {run,$,env}=load();const calls=[];
  $('hithink-form').querySelector=()=>null;$('reason-scan-days').reportValidity=()=>true;
  env.ctx={$,esc:String,days:()=>['最近归档日'],request:async(path,body)=>{
    calls.push([path,body]);return path==='/hithink-status'?{configured:false,message:'请配置',lookbackTradingDays:11,job:{state:'idle'}}:
      path==='/hithink-key'?{configured:true,message:'验证成功'}:{state:'done',message:'完成'};
  },refresh:async()=>{}};
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/reason-controls.js'),'utf8').replace('export function','function'));
  run("mount('settings',ctx)");await new Promise(r=>setImmediate(r));
  assert.equal($('reason-scan-days').value,11);
  $('hithink-key').value='fixture-only';await $('hithink-form').onsubmit({preventDefault(){},submitter:{value:'save'}});
  assert.equal(calls.at(-1)[0],'/hithink-key');assert.equal(calls.at(-1)[1].remember,true);
  assert.equal($('hithink-key').value,'');assert.doesNotMatch($('hithink-status').textContent,/fixture-only/);
  await $('reason-scan').onclick();assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-1))),['/reasons-collect',{day:'最近归档日',lookback:11}]);
});

test('manual imports are bound to the displayed archive and offline evidence never renders private notes',async()=>{
  const {run,$,env}=load('board-review.js');let saved,refreshed=0;
  const day='归档日',note={sourceLabel:'开盘啦',reason:'独有私注'};
  assert.equal(run("manualReasonNotes([{sourceLabel:'开盘啦',reason:'独有私注'}])"),'');
  env.served=true;env.ctx={$,esc:String,formatReviewTime:run('formatReviewTime'),frame:()=>({date:day,limitReasons:{allowManualImport:true,manualNotes:[note]}}),
    request:async(path,body)=>{saved=[path,body];return {count:1};},refresh:async()=>{refreshed++;}};
  run(fs.readFileSync(path.join(__dirname,'../web/scripts/reason-controls.js'),'utf8').replace('export function','function'));
  run("mount('import',ctx)");
  assert.match($('reason-import-list').innerHTML,/手工导入 · 开盘啦.*独有私注/);
  $('reason-import-text').value='test';await $('reason-import-form').onsubmit({preventDefault(){}});
  assert.deepEqual(JSON.parse(JSON.stringify(saved)),['/manual-theme-notes',{day,action:'save',text:'test'}]);assert.equal(refreshed,1);
});

test('reason timestamps use Shanghai minutes and include the year only across Shanghai years',()=>{
  const {run,env}=load('board-review.js');
  const ref='2026-01-01T00:00:00+08:00';
  env.ref=ref;
  assert.equal(run("formatReviewTime('2025-12-31T16:15:32.367412Z',ref)"),'01-01 00:15');
  assert.equal(run("formatReviewTime('2025-12-31T15:59:59Z',ref)"),'2025-12-31 23:59');
  assert.equal(run("formatReviewTime('2026-01-01 11:12:13',ref)"),'01-01 11:12');
  assert.equal(run("formatReviewTime('invalid ISO timezone',ref)"),'');
  assert.equal(run("formatReviewTime(null,ref)"),'');
  env.served=true;
  const body=run("evidenceMarkup({capturedAt:'2026-12-10T16:12:56.123456Z',manualNotes:[{sourceLabel:'笔记',updatedAt:'2024-12-30T23:41:22+08:00'}]})");
  assert.match(body,/12-11 00:12/);assert.match(body,/2024-12-30 23:41/);assert.doesNotMatch(body,/T\d\d:|\+08:00/);
});

test('settings credentials have distinct headings and reason notes default to a compact disclosure',()=>{
  const template=name=>fs.readFileSync(path.join(__dirname,'../web/templates',name),'utf8');
  assert.match(template('reason_settings.html'),/<section[^>]*aria-labelledby="reason-settings-title"[\s\S]*?<h2 id="reason-settings-title">同花顺扶摇 API/);
  assert.match(template('index.html'),/<section[^>]*aria-labelledby="feishu-config-title"[\s\S]*?<h2[^>]*>飞书推送配置<\/h2>[\s\S]*?<form id="feishu-form"/);
  const notes=template('reason_import.html');
  assert.match(notes,/<details id="reason-import"[^>]*>\s*<summary>导入外部复盘备注<\/summary>/);
  assert.doesNotMatch(notes,/<details[^>]*\bopen\b/);
  const css=fs.readFileSync(path.join(__dirname,'../web/styles/panels.css'),'utf8');
  assert.match(css,/:is\(\.reason-rank,\.reason-rank-head\)>:nth-child\(2\)\s*\{text-align:right/);
  assert.match(css,/#detail-feed \.seat-detail-scroll[^}]*padding-inline-end:/);
});
