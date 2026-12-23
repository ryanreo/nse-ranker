// Static & localhost data loader for dashboard/index.html.
// Loads /data/<id>.json exported by `python -m nse_ranker export`.
(function () {
  const store = {};          // id -> {status, data, message}
  const calcs = {};          // id -> {inputs, fn}
  const draws = {};          // name -> fn(el)
  const listeners = [];      // dash.onData callbacks
  const OPTIONAL = new Set(['calculations', 'backtest']);

  function ids() {
    const found = new Set(['calculations', 'backtest']);
    document.querySelectorAll('[data-source]').forEach((el) => {
      el.dataset.source.split(/\s+/).filter(Boolean).forEach((id) => found.add(id));
    });
    Object.values(calcs).forEach((c) => c.inputs.forEach((id) => found.add(id)));
    return [...found].filter((id) => !calcs[id]);
  }

  function runCalcs() {
    Object.entries(calcs).forEach(([id, calc]) => {
      const inputs = calc.inputs.map((input) => store[input]);
      if (inputs.every((d) => d && d.status === 'ok')) {
        try {
          store[id] = { status: 'ok', data: calc.fn(...inputs.map((d) => d.data)) };
        } catch (error) {
          store[id] = { status: 'error', data: [], message: String(error) };
        }
      } else {
        store[id] = { status: 'loading', data: [] };
      }
    });
  }

  function runDraw(name) {
    document.querySelectorAll(`[data-draw="${name}"]`).forEach((el) => {
      if (el.closest('[hidden]')) return;
      try { draws[name](el); } catch (error) { console.error(`drawing ${name}:`, error); }
    });
  }

  function redrawAll() {
    listeners.forEach((fn) => { try { fn(); } catch (error) { console.error(error); } });
    Object.keys(draws).forEach(runDraw);
  }

  window.dash = {
    data(id) {
      const d = store[id] || { status: 'loading', data: [] };
      const rows = Array.isArray(d.data) ? d.data : [];
      return { ...d, rows, columns: rows[0] ? Object.keys(rows[0]) : [], meta: [] };
    },
    onData(fn) { listeners.push(fn); try { fn(); } catch (error) { console.error(error); } },
    draw(name, fn) {
      if (fn) {
        draws[name] = typeof fn === 'function' ? fn : (el) => fn.update(el, fn.mount && fn.mount(el));
      }
      if (draws[name]) runDraw(name);
    },
    calc(id, { inputs, fn }) { calcs[id] = { inputs, fn }; },
    loader() {},
    colors: ['#3b6ea8', '#52c49c', '#c2703d', '#8a5aa8', '#b04a5a', '#5a8a8a', '#a8913b', '#6b6b6b'],
    params: () => ({}),
    setParams() {},
    resetParams() {},
    setLink(name) { history.replaceState(null, '', `#${name}`); },
    refresh() { load(); },
  };

  async function load() {
    const wanted = ids();
    await Promise.all(wanted.map(async (id) => {
      try {
        const response = await fetch(`/data/${encodeURIComponent(id)}.json`);
        if (!response.ok) throw new Error(`${response.status} ${await response.text()}`);
        store[id] = { status: 'ok', data: await response.json() };
      } catch (error) {
        store[id] = { status: 'error', data: [], message: String(error) };
        if (!OPTIONAL.has(id)) console.error(`data ${id}:`, error);
      }
    }));
    runCalcs();
    redrawAll();
    const missing = wanted.filter((id) => !OPTIONAL.has(id) && store[id].status !== 'ok');
    const note = document.getElementById('local-status');
    if (note) {
      note.textContent = missing.length
        ? `Couldn't load: ${missing.join(', ')}. Run "python -m nse_ranker export" and refresh.`
        : '';
    }
  }

  new MutationObserver(() => Object.keys(draws).forEach(runDraw))
    .observe(document.documentElement, { attributes: true, subtree: true, attributeFilter: ['hidden'] });
  let resizeTimer;
  window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(redrawAll, 150); });
  document.addEventListener('DOMContentLoaded', load);
})();
