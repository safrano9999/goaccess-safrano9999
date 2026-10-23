// Private per-site details alongside GoAccess' native panels.
(() => {
  const favicon = document.querySelector('link[rel~="icon"]') || document.createElement('link');
  favicon.rel = 'icon';
  favicon.type = 'image/svg+xml';
  favicon.href = '/assets/goaccess.svg';
  document.head.append(favicon);
  const node = (tag, text = '', cls = '') => {
    const value = document.createElement(tag);
    value.textContent = text;
    value.className = cls;
    return value;
  };
  const flag = code => /^[A-Z]{2}$/.test(code || '')
    ? String.fromCodePoint(...[...code].map(c => 0x1F1E6 + c.charCodeAt(0) - 65)) : '🌐';
  const fetchJSON = async path => {
    const response = await fetch(path, {cache: 'no-store', credentials: 'same-origin'});
    if (!response.ok) throw new Error('Report unavailable');
    return response.json();
  };
  const table = (headers, rows) => {
    const wrap = node('div', '', 'table-responsive');
    const element = node('table', '', 'table table-borderless table-hover');
    const head = node('thead');
    const heading = node('tr');
    headers.forEach(label => heading.append(node('th', label)));
    head.append(heading);
    const body = node('tbody');
    rows.forEach(values => {
      const row = node('tr');
      values.forEach(value => row.append(node('td', String(value ?? '—'))));
      body.append(row);
    });
    element.append(head, body);
    wrap.append(element);
    return wrap;
  };
  const age = ts => {
    const minutes = Math.max(0, Math.floor((Date.now() / 1000 - ts) / 60));
    return minutes < 60 ? `${minutes}m ago` : minutes < 1440 ? `${Math.floor(minutes / 60)}h ago` : `${Math.floor(minutes / 1440)}d ago`;
  };
  window.addEventListener('load', async () => {
    const stylesheet = node('link');
    stylesheet.rel = 'stylesheet';
    stylesheet.href = '/assets/dashboard.css';
    document.head.append(stylesheet);
    let sites;
    try { sites = await fetchJSON('/sites.json'); } catch (_) { return; }
    const current = sites.find(site => site.path === location.pathname.replace(/index\.html$/, ''))
      || sites.find(site => site.path === '/');
    const base = current.path;
    const installMenu = () => {
      const list = document.querySelector('.nav-list');
      if (!list || list.querySelector('[data-site-menu]')) return;
      const section = node('section');
      section.dataset.siteMenu = '1';
      section.append(node('h3', 'Websites'));
      const links = node('ul');
      sites.forEach(site => {
        const li = node('li');
        const link = node('a', site.name);
        link.href = site.path;
        if (site.path === base) { li.className = 'active'; link.setAttribute('aria-current', 'page'); }
        li.append(link);
        links.append(li);
      });
      section.append(links);
      list.prepend(section);
    };
    installMenu();
    new MutationObserver(installMenu).observe(document.body, {childList: true, subtree: true});
    const panels = document.getElementById('panels') || document.body;
    const row = node('div', '', 'row custom-traffic');
    const addPanel = title => {
      const column = node('div', '', 'col-md-12');
      const article = node('article');
      article.append(node('h2', title, 'gheader'));
      const content = node('div');
      article.append(content);
      column.append(article);
      row.append(column);
      return content;
    };
    const overview = addPanel('Web, API & MCP traffic');
    const visitorPanel = addPanel('Recent visitors and requests');
    const routesPanel = addPanel('API & MCP routes');
    panels.prepend(row);
    new MutationObserver(() => { if (panels.firstElementChild !== row) panels.prepend(row); })
      .observe(panels, {childList: true});
    let flags = true;
    const addCountryFlags = () => {
      if (!flags) return;
      const countries = new Set((window.GoAccess?.AppData.geolocation?.data || [])
        .flatMap(c => c.items || []).map(c => c.data).filter(c => /^[A-Z]{2} /.test(c)));
      document.querySelectorAll('#panel-geolocation td, #panel-hosts td').forEach(cell => {
        const label = cell.textContent.trim();
        if (countries.has(label) && !cell.querySelector('.geo-country-flag'))
          cell.prepend(node('span', flag(label.slice(0, 2)) + ' ', 'geo-country-flag'));
      });
    };
    new MutationObserver(addCountryFlags).observe(panels, {childList: true, subtree: true});
    let revision;
    const refresh = async () => {
      try {
        const feed = await fetchJSON(base + 'summary.json');
        if (revision && revision !== feed.revision) { location.reload(); return; }
        revision = feed.revision;
        flags = feed.country_flags;
        const country = code => `${flags ? flag(code) + ' ' : ''}${code || '??'}`;
        overview.replaceChildren(table(['Traffic', 'Total', 'Last 24h'], ['web', 'api', 'mcp']
          .map(kind => [kind.toUpperCase(), feed.total[kind] || 0, feed.last_24h[kind] || 0])));
        visitorPanel.replaceChildren(table(['When', 'Traffic', 'Type', 'Country', 'IP', 'Operating system', 'Browser', 'Method', 'Page', 'Status'],
          feed.visitors.map(v => [age(v.ts), v.kind.toUpperCase(), v.type, country(v.country), v.ip, v.os, v.browser, v.method, v.path, v.status])));
        visitorPanel.append(node('small', `Updated ${new Date(feed.generated_at).toLocaleString()}`, 'text-muted'));
        routesPanel.replaceChildren(table(['Traffic', 'Method', 'Path', 'Status', 'Requests'], feed.routes.filter(r => r.kind !== 'web')
          .map(r => [r.kind.toUpperCase(), r.method, r.path, r.status, r.requests])));
        addCountryFlags();
      } catch (_) { /* Retain the last readable report while a pull is running. */ }
    };
    await refresh();
    window.setInterval(refresh, 30000);
    try {
      const feed = await fetchJSON(base + 'demo-events.json');
      const panel = addPanel('Recent model tests');
      panel.append(table(['When', 'Model', 'Aggregator', 'Country', 'IP', 'Operating system', 'Browser', 'Result'],
        (feed.events || []).map(v => [age(v.ts), v.model, v.aggregator, `${flags ? flag(v.country) + ' ' : ''}${v.country || '??'}`,
          v.ip, v.os, v.browser, v.state === 'green' ? 'Passed' : 'Failed'])));
    } catch (_) { /* Model testing is an optional source-specific feed. */ }
    const attribution = node('p');
    const link = node('a', 'IP Geolocation by DB-IP');
    link.href = 'https://db-ip.com';
    link.rel = 'noopener noreferrer';
    attribution.append(link);
    document.body.append(attribution);
  });
})();
