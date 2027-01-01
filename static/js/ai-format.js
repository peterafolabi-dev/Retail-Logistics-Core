// Turns the assistant's markdown into clean HTML. Everything is escaped first, so nothing in an answer can run.
(function (root) {
  const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  const safe = u => /^(https?:\/\/|\/(?!\/)|mailto:|tel:)/i.test(u);

  function inline(text) {
    const keep = [], hold = h => `\u0001${keep.push(h) - 1}\u0001`;
    let t = String(text).replace(/`([^`\n]+)`/g, (_, c) => hold(`<code>${esc(c)}</code>`));
    t = t.replace(/!?\[([^\]\n]+)\]\(\s*([^)\s]+)[^)]*\)/g, (_, name, url) => {
      const label = esc(name.replace(/\*+/g, ''));
      if (!safe(url)) return hold(label);
      const out = /^https?:/i.test(url) ? ' target="_blank" rel="noopener noreferrer"' : '';
      return hold(`<a href="${esc(url)}"${out}>${label}</a>`);
    });
    t = esc(t)
      .replace(/\*\*\*(\S(?:.*?\S)?)\*\*\*/g, '<strong>$1</strong>')
      .replace(/\*\*(\S(?:.*?\S)?)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^\w*])\*([^\s*](?:[^*\n]*[^\s*])?)\*(?![\w*])/g, '$1<em>$2</em>')
      .replace(/(^|[\s(])__(\S(?:.*?\S)?)__(?=$|[\s).,!?:;])/g, '$1<strong>$2</strong>')
      .replace(/~~(.+?)~~/g, '<s>$1</s>')
      .replace(/(\d)\s?\*\s?(\d)/g, '$1 × $2')
      .replace(/\*+/g, ''); // a mark that closed nothing is noise
    return t.replace(/\u0001(\d+)\u0001/g, (_, i) => keep[i]);
  }

  const cells = l => l.trim().replace(/^\||\|$/g, '').replace(/\\\|/g, '\u0003').split('|').map(c => inline(c.trim().replace(/\u0003/g, '|')));
  const ITEM = /^(\s*)(?:([-*+•·▪●–])|(\d{1,3})[.)])\s+(.*)$/;

  function list(lines, i) {
    const first = lines[i].match(ITEM), pad = first[1].length, num = !!first[3], items = [];
    while (i < lines.length) {
      if (!lines[i].trim()) { // a blank line inside a list does not end it when the list goes on
        const n = lines[i + 1] && lines[i + 1].match(ITEM);
        if (n && n[1].length >= pad && (n[1].length > pad || !!n[3] === num)) { i++; continue; }
        break;
      }
      const m = lines[i].match(ITEM);
      if (m && m[1].length > pad + 1 && items.length) { const r = list(lines, i); items[items.length - 1] += r[0]; i = r[1]; continue; }
      if (m && m[1].length < pad) break;
      if (m) { if (!!m[3] !== num) break; items.push(inline(m[4])); i++; continue; }
      if (/^\s{2,}\S/.test(lines[i]) && items.length) { items[items.length - 1] += '<br>' + inline(lines[i].trim()); i++; continue; }
      break;
    }
    const start = num && first[3] !== '1' ? ` start="${+first[3]}"` : '', tag = num ? 'ol' : 'ul';
    return [`<${tag}${start}>${items.map(x => `<li>${x}</li>`).join('')}</${tag}>`, i];
  }

  function format(raw) {
    if (!raw) return '';
    const blocks = [], src = String(raw).replace(/\r\n?/g, '\n').replace(/\u0001/g, '')
      .replace(/```[^\n]*\n([\s\S]*?)(?:```|$)/g, (_, c) => `\n\u0002${blocks.push(c.replace(/\n$/, '')) - 1}\u0002\n`);
    const lines = src.split('\n'); let html = '', para = [], i = 0;
    const flush = () => { if (para.length) { html += `<p>${para.map(inline).join('<br>')}</p>`; para = []; } };
    while (i < lines.length) {
      const l = lines[i], t = l.trim(), code = t.match(/^\u0002(\d+)\u0002$/), h = t.match(/^(#{1,6})\s+(.+?)\s*#*$/);
      if (!t) { flush(); i++; continue; }
      if (code) { flush(); html += `<pre class="ai-chat-code"><code>${esc(blocks[code[1]])}</code></pre>`; i++; continue; }
      if (/^([-*_])(\s*\1){2,}$/.test(t)) { flush(); i++; continue; }
      if (h) { flush(); html += `<h4 class="ai-chat-heading">${inline(h[2].replace(/\*\*/g, ''))}</h4>`; i++; continue; }
      if (t.includes('|') && /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(lines[i + 1] || '')) {
        flush(); const head = cells(t), rows = []; i += 2;
        while (i < lines.length && lines[i].trim().includes('|')) rows.push(cells(lines[i++]));
        html += `<div class="ai-chat-table"><table><thead><tr>${head.map(c => `<th>${c}</th>`).join('')}</tr></thead><tbody>${rows.map(r => `<tr>${head.map((_, k) => `<td>${r[k] || ''}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
        continue;
      }
      if (ITEM.test(l)) { flush(); const r = list(lines, i); html += r[0]; i = r[1]; continue; }
      if (/^>\s?/.test(t)) { flush(); html += `<blockquote>${inline(t.replace(/^>\s?/, ''))}</blockquote>`; i++; continue; }
      para.push(t); i++;
    }
    flush();
    return html;
  }
  root.aiFormat = format;
  if (typeof module !== 'undefined') module.exports = format;
})(typeof window === 'undefined' ? globalThis : window);
