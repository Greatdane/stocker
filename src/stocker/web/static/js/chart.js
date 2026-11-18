// Draws a stock's chart with the vendored ECharts build (vendor/echarts.custom.min.js).
//
// It holds no words. Everything a person reads on a chart is written by the server:
// each point's hover, each line's name and each tick of the time axis come in the
// JSON, and the sentences shown when there is nothing to draw are in the page. Only
// the numbers along the price axis are written here, by the browser's own formatter
// in the page's language. Nothing ECharts would say for itself is left on: the hover
// and every axis label are given a formatter, the pointer prints nothing on an axis,
// and its description of a chart in words is never switched on.
//
// Colours are read from the page's CSS tokens each time a chart is drawn, so the
// dark theme and red for a rise are followed, and nothing here names a colour.
//
// The page marks where a chart goes with data-chart and carries the numbers of its
// first chart itself; it says in data-url where the numbers of a later one are, in data-kind whether it is a line or candles, and with data-volume
// that the volume pane is wanted. A link in the chart is followed by HTMX, which puts
// a new chart element in the place of the old one: each new one is drawn as it comes.
(function () {
  const root = document.documentElement;
  const dark = window.matchMedia('(prefers-color-scheme: dark)');
  // Each chart element and what was drawn in it: null while its numbers are fetched.
  const drawn = new Map();

  // How much of the chart's height the volume pane takes, and the room, in pixels,
  // kept for the labels of the time axis, of the price axis, and above the plot.
  const PANE = 0.22;
  const BELOW = 24;
  const BESIDE = 60;
  const ABOVE = 20;
  const GAP = 22;
  const SHADE = 0.1;
  // A line or a dot this far beyond the prices, as a share of the highest, is still
  // drawn within the price axis.
  const REACH = 0.15;

  function token(name) {
    return getComputedStyle(root).getPropertyValue(name).trim();
  }

  function colours() {
    return {
      up: token('--color-up'),
      down: token('--color-down'),
      alert: token('--color-alert'),
      ink: token('--color-ink'),
      soft: token('--color-soft'),
      faint: token('--color-faint'),
      rule: token('--color-rule'),
      sheet: token('--color-sheet'),
      font: getComputedStyle(document.body).fontFamily,
    };
  }

  // The browser's own way of writing a number in the page's language.
  function writer(options) {
    try {
      return new Intl.NumberFormat(root.lang || undefined, options);
    } catch {
      return new Intl.NumberFormat(undefined, options);
    }
  }

  // The hover: one line of text for each thing to say, never markup.
  function hover(lines) {
    const box = document.createElement('div');
    for (const text of lines) {
      const line = document.createElement('div');
      line.textContent = text;
      box.append(line);
    }
    return box;
  }

  function option(payload, el, c) {
    const points = payload.points;
    const compared = payload.compared;
    const candles = el.dataset.kind === 'candles' && !compared;
    const volume = 'volume' in el.dataset;
    const at = new Map(points.map((point, index) => [point.t, index]));
    const closes = points.map((point) => Number(point.c));
    const trend =
      payload.direction === 'up' ? c.up : payload.direction === 'down' ? c.down : c.soft;
    const share = writer({ style: 'percent', maximumFractionDigits: 1 });
    const count = writer({ notation: 'compact' });

    // Where each trade's dot goes: on its point, at its price, or on the line when
    // it has no price to be at (shares that were received for nothing).
    const dots = payload.markers.map((marker) => {
      const index = at.get(marker.t);
      const paid = Number(marker.price);
      return { index, y: paid > 0 ? paid : closes[index], side: marker.side, label: marker.label };
    });
    const levels = payload.lines.map((line) => ({
      y: Number(line.price),
      label: line.label,
      colour: line.kind === 'alert' ? c.alert : line.kind === 'cost' ? c.soft : c.faint,
      dash: line.kind === 'cost' ? 'dotted' : 'dashed',
    }));

    // The price axis is drawn around the prices. A line or a dot a little outside
    // them widens it, and one far outside does not: the prices would be squashed flat.
    const lows = points.map((point) => Number(candles ? point.l : point.c));
    const highs = points.map((point) => Number(candles ? point.h : point.c));
    const low = Math.min(...lows);
    const high = Math.max(...highs);
    const span = high - low || Math.abs(high) || 1;
    const reach = Math.max(span, Math.abs(high) * REACH);
    const near = [...levels, ...dots]
      .map((mark) => mark.y)
      .filter((y) => y >= low - reach && y <= high + reach);
    // As many decimals on the price axis as tell its ticks apart, the same on each.
    const shown = Math.max(high, ...near) - Math.min(low, ...near) || span;
    const places = Math.min(Math.max(1 - Math.floor(Math.log10(shown)), 0), 8);
    const price = writer({ minimumFractionDigits: places, maximumFractionDigits: places });

    const said = (hovered) => {
      const index = (Array.isArray(hovered) ? hovered[0] : hovered).dataIndex;
      const lines = [compared ? compared.labels[index] : points[index].label];
      for (const dot of dots) {
        if (dot.index === index) lines.push(dot.label);
      }
      return hover(lines);
    };

    const sparse = points.some((point) => point.tick === '');
    const time = (gridIndex, labelled) => ({
      type: 'category',
      gridIndex,
      data: points.map((point) => point.t),
      boundaryGap: candles || volume,
      axisLine: { lineStyle: { color: c.rule } },
      axisTick: { show: false },
      axisLabel: {
        formatter: (t) => points[at.get(t)].tick,
        show: labelled,
        color: c.soft,
        hideOverlap: true,
        interval: sparse ? (index) => points[index].tick !== '' : 'auto',
      },
    });
    const beside = (gridIndex, write, fromNought, ticks) => ({
      type: 'value',
      gridIndex,
      // Prices are drawn around where they are; a volume is measured from nothing.
      scale: !fromNought,
      position: 'right',
      splitNumber: ticks,
      axisLabel: { formatter: write, color: c.soft },
      splitLine: { lineStyle: { color: c.rule } },
    });

    const marks = {
      markPoint: {
        silent: true,
        animation: false,
        symbol: 'circle',
        symbolSize: 9,
        label: { show: false },
        data: dots.map((dot) => ({
          coord: [dot.index, dot.y],
          // A buy is a full dot and a sale a ring: told apart without a colour.
          itemStyle: {
            color: dot.side === 'sell' ? c.sheet : dot.side === 'buy' ? c.ink : c.soft,
            borderColor: dot.side === 'received' ? c.soft : c.ink,
            borderWidth: 2,
          },
        })),
      },
      markLine: {
        silent: true,
        animation: false,
        symbol: 'none',
        data: levels.map((level) => ({
          yAxis: level.y,
          lineStyle: { color: level.colour, type: level.dash, width: 1.5 },
          label: {
            formatter: () => level.label,
            position: 'insideStartTop',
            color: level.colour,
            fontSize: 11,
            // Read over whatever is drawn behind it.
            backgroundColor: c.sheet,
            padding: [1, 3],
          },
        })),
      },
    };

    const series = [];
    if (compared) {
      series.push({
        type: 'line',
        data: compared.own.map(Number),
        showSymbol: points.length === 1,
        lineStyle: { color: c.ink, width: 1.75 },
        itemStyle: { color: c.ink },
      });
      series.push({
        type: 'line',
        // Where the other has no bar there is a gap, never a nought.
        data: compared.other.map((value) => (value === null ? null : Number(value))),
        showSymbol: points.length === 1,
        connectNulls: false,
        lineStyle: { color: c.soft, width: 1.75, type: 'dashed' },
        itemStyle: { color: c.soft },
      });
    } else if (candles) {
      series.push({
        type: 'candlestick',
        data: points.map((point) => [point.o, point.c, point.l, point.h].map(Number)),
        itemStyle: { color: c.up, color0: c.down, borderColor: c.up, borderColor0: c.down },
        ...marks,
      });
    } else {
      series.push({
        type: 'line',
        data: closes,
        showSymbol: points.length === 1,
        symbol: 'circle',
        lineStyle: { color: trend, width: 1.75 },
        itemStyle: { color: trend },
        areaStyle: { color: trend, opacity: SHADE },
        ...marks,
      });
    }
    if (near.length > 0) {
      // Drawn as nothing: it is there so that the price axis reaches these values.
      series.push({
        type: 'line',
        data: [
          [0, Math.min(...near)],
          [0, Math.max(...near)],
        ],
        silent: true,
        showSymbol: false,
        lineStyle: { opacity: 0 },
      });
    }

    const pane = Math.round(el.clientHeight * PANE);
    const grid = [
      { left: 4, right: BESIDE, top: ABOVE, bottom: volume ? BELOW + pane + GAP : BELOW },
    ];
    const xAxis = [time(0, !volume)];
    const yAxis = [
      beside(0, (value) => (compared ? share.format(value / 100) : price.format(value)), false),
    ];
    if (volume) {
      grid.push({ left: 4, right: BESIDE, bottom: BELOW, height: pane });
      xAxis.push(time(1, true));
      yAxis.push(beside(1, (value) => count.format(value), true, 2));
      series.push({
        type: 'bar',
        xAxisIndex: 1,
        yAxisIndex: 1,
        // A volume nobody gave is no bar, never a bar of nothing.
        data: points.map((point) => (point.v === null ? null : point.v)),
        itemStyle: { color: c.faint },
        silent: true,
      });
    }

    return {
      animation: false,
      textStyle: { fontFamily: c.font },
      tooltip: {
        formatter: said,
        trigger: 'axis',
        confine: true,
        backgroundColor: c.sheet,
        borderColor: c.rule,
        textStyle: { color: c.ink, fontSize: 13 },
        axisPointer: { type: 'line', lineStyle: { color: c.faint } },
      },
      axisPointer: { label: { show: false }, link: [{ xAxisIndex: 'all' }] },
      grid,
      xAxis,
      yAxis,
      series,
    };
  }

  // Put a sentence the server wrote in the chart's place.
  function instead(el, which, text) {
    const sentence = el.parentElement.querySelector(which);
    if (text) sentence.textContent = text;
    sentence.hidden = false;
    el.hidden = true;
  }

  function draw(el) {
    const state = drawn.get(el);
    if (state) state.chart.setOption(option(state.payload, el, colours()), true);
  }

  // What the page itself carries for its first chart, taken away once read: a chart
  // put in its place later has other numbers, and those are fetched.
  function carried() {
    const held = document.getElementById('chart-data');
    if (!held) return null;
    held.remove();
    try {
      return JSON.parse(held.textContent);
    } catch {
      return null;
    }
  }

  async function load(el) {
    drawn.set(el, null);
    let payload = carried();
    if (!payload) {
      try {
        const answer = await fetch(el.dataset.url);
        if (!answer.ok) throw new Error();
        payload = await answer.json();
      } catch {
        instead(el, '[data-chart-failed]');
        return;
      }
    }
    if (!el.isConnected) return;
    // Something that is not a chart's numbers at all is a chart that failed.
    if (!Array.isArray(payload.points)) {
      instead(el, '[data-chart-failed]');
      return;
    }
    if (payload.points.length === 0) {
      instead(el, '[data-chart-empty]', payload.empty);
      return;
    }
    if (!window.echarts) {
      instead(el, '[data-chart-failed]');
      return;
    }
    // Whatever an earlier drawing left behind, as when the browser goes back a page.
    el.replaceChildren();
    const chart = window.echarts.init(el);
    const watcher = new ResizeObserver(() => chart.resize());
    watcher.observe(el);
    drawn.set(el, { chart, payload, watcher });
    draw(el);
  }

  function start() {
    // A chart whose element has left the page is put away.
    for (const [el, state] of drawn) {
      if (el.isConnected) continue;
      if (state) {
        state.watcher.disconnect();
        state.chart.dispose();
      }
      drawn.delete(el);
    }
    for (const el of document.querySelectorAll('[data-chart]')) {
      if (!drawn.has(el) && !el.hidden) load(el);
    }
  }

  // The device went dark or light: the same charts, in the colours the page has now.
  dark.addEventListener('change', () => {
    for (const el of drawn.keys()) draw(el);
  });
  document.addEventListener('htmx:afterSettle', start);
  document.addEventListener('htmx:historyRestore', start);
  start();
})();
