// This module fragment runs after the date options are populated and before the panels render.
if (data[0]?._panelsGzip) {
  try {
    const bytes = Uint8Array.from(atob(data[0]._panelsGzip), c => c.charCodeAt(0));
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
    Object.assign(data[0], await new Response(stream).json());
    delete data[0]._panelsGzip;
  } catch {
    const response = await fetch('/session?' + new URLSearchParams({day:data[0].date}));
    if (!response.ok) {
      $('archive-load-status').textContent = '归档暂时无法读取，请刷新重试。';
      throw new Error('无法读取首日归档');
    }
    data[0] = await response.json();
  }
}
