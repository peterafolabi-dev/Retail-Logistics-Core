// node scripts/test_ai_format.js : awkward model answers must come out clean
const f = require('../static/js/ai-format.js'), a = require('assert');
const text = h => h.replace(/<[^>]+>/g, '');
const CASES = {
  '* one\n* two': '<ul><li>one</li><li>two</li></ul>',
  '- **Phone**: good\n- *Case*': '<ul><li><strong>Phone</strong>: good</li><li><em>Case</em></li></ul>',
  '1. a\n\n2. b\n\n3. c': '<ol><li>a</li><li>b</li><li>c</li></ol>',
  '1) a\n2) b': '<ol><li>a</li><li>b</li></ol>',
  '- a\n  - b\n  - c\n- d': '<ul><li>a<ul><li>b</li><li>c</li></ul></li><li>d</li></ul>',
  '1. a\n   - x\n2. b': '<ol><li>a<ul><li>x</li></ul></li><li>b</li></ol>',
  '**open and never closed': '<p>open and never closed</p>',
  'a * b ** c': '<p>a  b  c</p>',
  '3 * 4 = 12': '<p>3 × 4 = 12</p>',
  '### Big title': '<h4 class="ai-chat-heading">Big title</h4>',
  '| A | B |\n|---|:-:|\n| **1** | 2 |': '<div class="ai-chat-table"><table><thead><tr><th>A</th><th>B</th></tr></thead><tbody><tr><td><strong>1</strong></td><td>2</td></tr></tbody></table></div>',
  '[**Shoe**](/products/product/5/), ₦5,000': '<p><a href="/products/product/5/">Shoe</a>, ₦5,000</p>',
  '[x](javascript:alert(1))': '<p>x)</p>',
  '<img src=x onerror=alert(1)>': '<p>&lt;img src=x onerror=alert(1)&gt;</p>',
  '[a](/x" onclick="y)': '<p><a href="/x&quot;">a</a></p>',
  'one\ntwo\n\nthree': '<p>one<br>two</p><p>three</p>',
  '***\ntext\n---': '<p>text</p>',
  '```js\nlet a = "**x**";\n```': '<pre class="ai-chat-code"><code>let a = &quot;**x**&quot;;</code></pre>',
  'use `a*b*c` here': '<p>use <code>a*b*c</code> here</p>',
  '**Battery:**lasts long': '<p><strong>Battery:</strong>lasts long</p>',
};
let bad = 0;
for (const [i, want] of Object.entries(CASES)) { const got = f(i); if (got !== want) { bad++; console.log('IN  ', JSON.stringify(i), '\nWANT', want, '\nGOT ', got, '\n'); } }
// random marks: never a stray asterisk outside code, never a raw tag from the text
for (let k = 0; k < 20000; k++) { const s = Array.from({ length: 30 }, () => '*_#-1. \n|a<b>[]()`~'[Math.floor(Math.random() * 19)]).join(''), h = f(s); a.ok(!/\*/.test(text(h.replace(/<code>[\s\S]*?<\/code>/g, ''))), JSON.stringify(s) + h); a.ok(!/<(?!\/?(p|ul|ol|li|strong|em|s|a|code|pre|h4|br|blockquote|div|table|thead|tbody|tr|th|td)\b)/.test(h), h); }
console.log(bad ? bad + ' wrong' : Object.keys(CASES).length + ' answers and 20,000 random ones are clean'); process.exit(bad ? 1 : 0);
