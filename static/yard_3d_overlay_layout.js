/*
 * Yard 3D overlay placement only.
 * Measures existing visible panels and reserves separate on-screen areas.
 * Does not touch Three.js, crane configuration, filters, dispatch handlers,
 * data, PostgreSQL or simulation logic.
 */
(function () {
  'use strict';
  const $ = id => document.getElementById(id);
  const root = document.documentElement;
  let scheduled = false;
  let lastValues = new Map();

  function assign(name, value) {
    const stringValue = String(value);
    if (lastValues.get(name) !== stringValue) {
      root.style.setProperty(name, stringValue);
      lastValues.set(name, stringValue);
    }
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(function () {
      scheduled = false;
      place();
    });
  }

  function place() {
    const filters = $('filters');
    const tools = $('tools-card');
    const dispatch = $('dispatchDrawerBtn');
    const crane = $('ef-crane-demo-panel');
    if (!filters || !tools || !dispatch || !crane) return;

    const viewportWidth = document.documentElement.clientWidth || window.innerWidth;
    const viewportHeight = window.innerHeight;
    const mobileTemplate = !!document.querySelector('link[href*="yard_3d_view.mobile.css"]');
    const mobile = mobileTemplate || viewportWidth <= 768;
    const mode = mobile ? 'mobile' : 'desktop';
    if (root.dataset.yardOverlayMode !== mode) root.dataset.yardOverlayMode = mode;

    if (mobile) {
      // Keep the existing mobile Filters/Crane/Dispatch action row.  Give the
      // Legends and NavCube a separate shared bottom edge and horizontal dock.
      assign('--yard-mobile-filters-limit', Math.max(105, Math.floor(viewportHeight * .43)) + 'px');
      assign('--yard-mobile-tools-limit', Math.max(65, Math.floor(viewportHeight * .24)) + 'px');
      const nav = $('ui-overlay');
      const navCanvas = $('navcube');
      const navBounds = nav && nav.getBoundingClientRect();
      const navWidth = Math.max(60, Math.min(130, Math.ceil(
        (navBounds && navBounds.width) || ((navCanvas && navCanvas.offsetWidth) || 60) + 10
      )));
      const navGap = 10;
      const navRight = 10;
      // The existing bottom ticker must remain readable below both controls.
      const ticker = $('made-by-marquee');
      const tickerBounds = ticker && ticker.getBoundingClientRect();
      const tickerHeight = (tickerBounds && tickerBounds.height > 0 &&
        tickerBounds.bottom > viewportHeight - 5) ? Math.ceil(tickerBounds.height) : 32;
      const bottomDock = Math.max(32, tickerHeight + 7);
      assign('--yard-mobile-dock-bottom', bottomDock + 'px');
      assign('--yard-mobile-nav-right', navRight + 'px');
      assign('--yard-mobile-legend-right', (navRight + navWidth + navGap) + 'px');

      let filterBottom = filters.getBoundingClientRect().bottom;
      const legendTop = tools.getBoundingClientRect().top;
      let top = Math.ceil(filterBottom + 9);
      // Keep the launcher row above the legend when extreme landscape sizes
      // leave too little room; the filter contents remain internally scrollable.
      if (top + 60 > legendTop - 8) {
        const deficit = top + 60 - (legendTop - 8);
        const limit = Math.max(66, Math.floor(viewportHeight * .43 - deficit - 3));
        assign('--yard-mobile-filters-limit', limit + 'px');
        filterBottom = filters.getBoundingClientRect().bottom;
        top = Math.ceil(filterBottom + 9);
      }
      assign('--yard-mobile-action-top', Math.max(6, top) + 'px');
      return;
    }

    const sideGap = viewportWidth <= 1100 ? 14 : 18;
    const bottom = viewportHeight < 620 ? 38 : 48; // Keep the existing bottom ticker clear.
    const filterLimit = Math.min(290, Math.max(120, Math.floor(viewportHeight * .35)));
    assign('--yard-filters-limit', filterLimit + 'px');
    assign('--yard-bottom', bottom + 'px');

    const filterRect = filters.getBoundingClientRect();
    const dispatchHeight = dispatch.offsetHeight || 44;
    const dispatchTop = Math.ceil(filterRect.bottom + 10);
    const craneTop = Math.ceil(dispatchTop + dispatchHeight + 10);
    assign('--yard-dispatch-top', dispatchTop + 'px');
    assign('--yard-crane-top', craneTop + 'px');

    const craneRect = crane.getBoundingClientRect();
    const left = Math.round(filterRect.left || sideGap);
    const leftColumnRight = Math.max(left + 150, Math.round(craneRect.left - 12));
    const leftColumnWidth = Math.max(150, leftColumnRight - left);
    assign('--yard-overlay-left', left + 'px');
    assign('--yard-left-column-right', leftColumnRight + 'px');
    assign('--yard-left-column-width', leftColumnWidth + 'px');
    assign('--yard-content-top', Math.ceil(filterRect.bottom + 10) + 'px');

    // Reserve the NavCube's measured width FIRST, then measure the resulting
    // Legends rectangle.  Avoid the old height-based parking rule entirely.
    const freeHeight = viewportHeight - bottom - filterRect.bottom - 18;
    const legendLimit = Math.min(150, Math.max(49, Math.floor(freeHeight * .36)));
    assign('--yard-tools-limit', legendLimit + 'px');

    const navOverlay = $('ui-overlay');
    const navCube = $('navcube');
    const navRect = navOverlay && navOverlay.getBoundingClientRect();
    const navWidth = Math.max(60, Math.min(160, Math.ceil(
      (navRect && navRect.width) || ((navCube && navCube.offsetWidth) || 90) + 10
    )));
    const navGap = 12;
    // The right-hand crane column is never entered by either docked control.
    const rightEdge = Math.max(left + navWidth + navGap + 155,
      Math.min(viewportWidth - 8, leftColumnRight - 5));
    const navRight = Math.max(8, viewportWidth - rightEdge);
    assign('--yard-legend-right', (navRight + navWidth + navGap) + 'px');

    const toolsRect = tools.getBoundingClientRect();
    assign('--yard-tools-real-height', Math.ceil(toolsRect.height) + 'px');
    assign('--yard-tools-top', Math.floor(toolsRect.top) + 'px');
    // For collapsed Legends, dock immediately beside its actual short bar,
    // rather than leaving the cube far away at the end of the empty column.
    const rightLimit = rightEdge - navWidth;
    const adjacentLeft = Math.min(rightLimit, Math.ceil(toolsRect.right + navGap));
    const navLeft = Math.max(left + 155 + navGap, adjacentLeft);
    assign('--yard-navcube-right', Math.max(8, viewportWidth - navLeft - navWidth) + 'px');
    assign('--yard-navcube-bottom', Math.max(0, Math.ceil(viewportHeight - toolsRect.bottom)) + 'px');
  }

  function start() {
    place();
    window.addEventListener('resize', schedule, { passive: true });
    window.addEventListener('orientationchange', schedule, { passive: true });
    window.addEventListener('load', schedule, { passive: true });
    if (window.visualViewport) window.visualViewport.addEventListener('resize', schedule, { passive: true });
    for (const id of ['filtersToggle', 'legendToggle', 'efCraneCollapse', 'navToggle']) {
      const btn = $(id);
      if (btn) btn.addEventListener('click', function () {
        schedule();
        requestAnimationFrame(schedule);
      }, { passive: true });
    }
    if (window.ResizeObserver) {
      const ro = new ResizeObserver(schedule);
      for (const id of ['filters', 'tools-card', 'ef-crane-demo-panel']) {
        const node = $(id);
        if (node) ro.observe(node);
      }
    }
    if (window.MutationObserver) {
      const watch = new MutationObserver(schedule);
      for (const id of ['filters', 'tools-card', 'ef-crane-demo-panel']) {
        const node = $(id);
        if (node) watch.observe(node, { attributes: true, attributeFilter: ['class'] });
      }
      watch.observe(document.body, { attributes: true, attributeFilter: ['class', 'style'] });
    }
    schedule();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})();
