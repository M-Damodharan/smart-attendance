/**
 * SBG Smart Attendance - Client-Side Full-Page Phrase Translator
 * Translates remaining static/dynamic UI labels, form fields, statuses,
 * and placeholders into the user's selected language without touching user data.
 */
(function () {
  if (!window.SBG_LANG || window.SBG_LANG === 'en') return;
  const PHRASES = window.SBG_PHRASES || {};
  const keys = Object.keys(PHRASES);
  if (!keys.length) return;
  const PHRASES_LOWER = {};
  for (const k of keys) PHRASES_LOWER[k.toLowerCase()] = PHRASES[k];

  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEXTAREA', 'CODE', 'PRE']);

  function lookup(s) {
    return PHRASES[s] || PHRASES_LOWER[s.toLowerCase()] || null;
  }

  function translateSegment(seg) {
    const m = seg.match(/^(\s*)(.*?)(\s*)$/);
    if (!m) return seg;
    const [, lead, core, trail] = m;
    if (!core) return seg;

    const direct = lookup(core);
    if (direct) {
      return lead + direct + trail;
    }

    // Pattern: "Leave balance 2026" -> "<translated> 2026"
    if (PHRASES['Leave balance'] && /^Leave balance\s+(\d{4})$/.test(core)) {
      return lead + core.replace(/^Leave balance\s+(\d{4})$/, PHRASES['Leave balance'] + ' $1') + trail;
    }

    // Pattern: "CL left" -> "CL <translated>"
    if (PHRASES['left'] && /^([A-Z]{1,6})\s+left$/.test(core)) {
      return lead + core.replace(/^([A-Z]{1,6})\s+left$/, '$1 ' + PHRASES['left']) + trail;
    }

    // Pattern: "1.5 day(s)" -> "1.5 <translated>"
    if (PHRASES['day(s)'] && /^([\d.]+)\s+day\(s\)$/.test(core)) {
      return lead + core.replace(/^([\d.]+)\s+day\(s\)$/, '$1 ' + PHRASES['day(s)']) + trail;
    }

    // Pattern: "2.0 Days/mo" or "30 Days"
    if (PHRASES['Days/mo'] && /^([\d.]+)\s+Days\/mo$/i.test(core)) {
      return lead + core.replace(/^([\d.]+)\s+Days\/mo$/i, '$1 ' + PHRASES['Days/mo']) + trail;
    }
    if (PHRASES['Days'] && /^([\d.]+)\s+Days$/i.test(core)) {
      return lead + core.replace(/^([\d.]+)\s+Days$/i, '$1 ' + PHRASES['Days']) + trail;
    }

    // Pattern: "Monthly Basic: ₹"
    if (PHRASES['Monthly Basic'] && /^Monthly Basic:\s*(.*)$/i.test(core)) {
      return lead + core.replace(/^Monthly Basic:\s*(.*)$/i, PHRASES['Monthly Basic'] + ': $1') + trail;
    }

    // Pattern: "Label:" -> "<translated>:"
    if (core.endsWith(':')) {
      const base = core.slice(0, -1).trim();
      const tr = lookup(base);
      if (tr) {
        return lead + tr + ':' + trail;
      }
    }

    // Pattern: "Reason: some text" -> "<translated>: some text"
    const colonIdx = core.indexOf(': ');
    if (colonIdx > 0 && colonIdx < 32) {
      const prefix = core.slice(0, colonIdx).trim();
      const tr = lookup(prefix);
      if (tr) {
        return lead + tr + ': ' + core.slice(colonIdx + 2) + trail;
      }
    }

    return seg;
  }

  function translateText(raw) {
    if (!raw || !raw.trim()) return raw;
    const direct = translateSegment(raw);
    if (direct !== raw) return direct;

    // Split by common UI separators (" · ", " • ")
    for (const sep of [' · ', ' • ']) {
      if (raw.includes(sep)) {
        const parts = raw.split(sep).map(translateSegment);
        const joined = parts.join(sep);
        if (joined !== raw) return joined;
      }
    }
    return raw;
  }

  function walkAndTranslate(root) {
    if (!root) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const p = node.parentElement;
        if (!p || SKIP_TAGS.has(p.tagName)) return NodeFilter.FILTER_REJECT;
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });

    const nodes = [];
    let cur;
    while ((cur = walker.nextNode())) nodes.push(cur);
    for (const n of nodes) {
      const next = translateText(n.nodeValue);
      if (next !== n.nodeValue) n.nodeValue = next;
    }

    if (root.querySelectorAll) {
      root.querySelectorAll('[placeholder], [title], [aria-label]').forEach((el) => {
        for (const attr of ['placeholder', 'title', 'aria-label']) {
          const v = el.getAttribute(attr);
          if (v) {
            const tv = translateText(v);
            if (tv !== v) el.setAttribute(attr, tv);
          }
        }
      });
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    walkAndTranslate(document.body);
    const obs = new MutationObserver((muts) => {
      for (const m of muts) {
        for (const added of m.addedNodes) {
          if (added.nodeType === 1 && !SKIP_TAGS.has(added.tagName)) {
            walkAndTranslate(added);
          } else if (added.nodeType === 3 && added.parentElement && !SKIP_TAGS.has(added.parentElement.tagName)) {
            const next = translateText(added.nodeValue);
            if (next !== added.nodeValue) added.nodeValue = next;
          }
        }
      }
    });
    obs.observe(document.body, { childList: true, subtree: true });
  });
})();
