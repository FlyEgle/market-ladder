const cloud = $('industry-cloud');
let cloudRows = [];
const industryLabels = {
  '计算机、通信和其他电子设备制造业':'电子设备', '化学原料和化学制品制造业':'化工',
  '有色金属冶炼和压延加工业':'有色冶炼', '橡胶和塑料制品业':'橡塑制品', '非金属矿物制品业':'非金属矿物',
  '电力、热力生产和供应业':'电力热力', '软件和信息技术服务业':'软件服务',
  '铁路、船舶、航空航天和其他运输设备制造业':'运输设备', '有色金属矿采选业':'有色矿业',
  '酒、饮料和精制茶制造业':'酒饮料茶', '废弃资源综合利用业':'废物利用',
  '水的生产和供应业':'供水', '皮革、毛皮、羽毛及其制品和制鞋业':'皮革制鞋',
  '商务服务业':'商务服务', '房地产业':'房地产', '纺织业':'纺织',
};

function cloudLayout(records, width, height) {
  const total = records.reduce((sum, row) => sum + row.count, 0);
  const items = [...records].sort((a,b) => b.count - a.count)
    .map(row => ({row, area:row.count / total * width * height}));
  const tiles = [];
  let x = 0, y = 0, next = 0;
  while (next < items.length) {
    const side = Math.min(width, height);
    const start = next++;
    const first = items[start].area;
    let area = first;
    const worst = (sum, smallest) => Math.max(side * side * first / (sum * sum), sum * sum / (side * side * smallest));
    while (next < items.length) {
      const candidate = items[next].area;
      if (worst(area + candidate, candidate) > worst(area, items[next - 1].area)) break;
      area += candidate;
      next++;
    }
    const alongHeight = width >= height;
    const thickness = area / side;
    let offset = 0;
    for (const item of items.slice(start, next)) {
      const length = item.area / thickness;
      tiles.push({row:item.row, x:x + (alongHeight ? 0 : offset), y:y + (alongHeight ? offset : 0),
        width:alongHeight ? thickness : length, height:alongHeight ? length : thickness});
      offset += length;
    }
    if (alongHeight) { x += thickness; width -= thickness; }
    else { y += thickness; height -= thickness; }
  }
  return tiles;
}

function paintIndustryCloud() {
  const {width,height} = cloud.getBoundingClientRect();
  if (!cloudRows.length || width <= 0 || height <= 0) return;
  const focused = cloud.contains(document.activeElement) ? document.activeElement.dataset.group : undefined;
  const high = Math.max(...cloudRows.map(row => row.effective));
  const tiles = cloudLayout(cloudRows, width, height);
  cloud.innerHTML = tiles.map(tile => {
    const {row} = tile;
    const fullName = cleanIndustry(row.name);
    const name = industryLabels[fullName] || fullName.replace(/制造业$/, '');
    const tone = Math.min(4, Math.floor(Math.sqrt(row.effective / high) * 5));
    const title = fullName + ' · 涨停 ' + row.count + ' 只 · 有效 ' + row.effective;
    const compact = tile.width < 100 || tile.height < 57;
    return '<button class="cloud-tile tone-' + tone + (compact ? ' compact' : '') + '" data-group="' + esc(row.key) +
      '" aria-pressed="' + (state.group === row.key) + '" aria-label="' + esc(title) + '" title="' + esc(title) +
      '" style="--x:' + tile.x + 'px;--y:' + tile.y + 'px;--w:' + tile.width + 'px;--h:' + tile.height + 'px">' +
      '<span class="cloud-name">' + esc(name) + '</span><strong class="cloud-number">' + row.count + '<small> 只</small></strong></button>';
  }).join('');
  if (focused) [...cloud.children].find(tile => tile.dataset.group === focused)?.focus({preventScroll:true});
}

function renderIndustryCloud(rows, session) {
  cloudRows = rows.filter(row => row.count > 0);
  const hasRows = cloudRows.length > 0;
  cloud.hidden = !hasRows;
  $('cloud-legend').hidden = !hasRows;
  $('industry-empty').hidden = hasRows;
  if (hasRows) paintIndustryCloud();
  else $('industry-empty').innerHTML = session ? '<div class="empty">本日未匹配到有确认涨停的行业。</div>' : pending;
}

new ResizeObserver(paintIndustryCloud).observe(cloud);
