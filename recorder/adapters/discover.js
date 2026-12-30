() => {
  const first = selectors => selectors.find(s => document.querySelector(s)) || "";
  const links = Array.from(document.querySelectorAll("a[href]")).filter(a =>
    a.origin === location.origin && a.href !== location.href && !a.hash);
  const ep = links.filter(a => /(?:episode|\/ep[-_/]?\d|\/watch|[?&]ep=|\d+\s*[화회]|ep\.?\s*\d)/i
    .test(a.pathname + a.search + " " + a.textContent + " " + a.className));
  const patterns = [...new Set(ep.map(a => (a.pathname + a.search).replace(/\d+/g, "{n}")))].slice(0, 8);
  const selector = (items, fallback) => {
    const a = items[0];
    if (!a) return fallback;
    if (a.classList.length) return "a." + CSS.escape(a.classList[0]) + "[href]";
    const prefix = a.pathname.match(/^\/[a-z_-]+\//i)?.[0];
    if (prefix) return 'a[href*="' + prefix + '"]';
    if (a.parentElement.id) return "#" + CSS.escape(a.parentElement.id) + " a[href]";
    return fallback;
  };
  const titles = [...document.querySelectorAll("h1, [itemprop=name], h2, title")]
    .map(el => el.textContent.trim().slice(0,150)).filter(Boolean).slice(0,6);
  const spec = {
    home: location.href,
    search: first(['input[type=search]', 'input[name=q]', 'input[name=keyword]',
                   'input[placeholder*="검색"]','form[role=search] input','input[name*=search i]']),
    submit: "",
    results: first([".results a[href]", ".search-results a[href]", "a.result[href]"])
      || selector(links.filter(a => /\/(title|series|show|anime)\//i.test(a.pathname)), "main a[href]"),
    episodes: first([".episodes a[href]", "a.episode[href]", "[data-episode][href]"])
      || selector(ep, 'a[href*="episode"],a[href*="/watch/"]'),
    video: "video",
    title: first(["h1", "[itemprop=name]", "title"]),
    quality: first(['select[name*=quality i]', 'select[id*=quality i]', 'select.quality']),
    previous: first(['a[rel=prev]', 'a.prev']),
    next: first(['a[rel=next]', 'a.next'])
  };
  return {spec, titles, patterns, examples: ep.slice(0,4).map(a => a.textContent.trim().slice(0,100))};
}
