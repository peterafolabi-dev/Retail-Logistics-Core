/* Madam Risi and her stall. The bargaining itself happens on the server (products/bargain.py); this only draws and speaks. */
import * as THREE from 'three';

const $ = (q) => root.querySelector(q), root = document.querySelector('[data-stall]'), still = matchMedia('(prefers-reduced-motion: reduce)').matches;
const naira = (n) => '₦' + Math.round(n).toLocaleString('en-NG'), clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x)), lerp = (a, b, k) => a + (b - a) * k;

function ankara(a, b, c, size = 256) {
  const k = document.createElement('canvas'); k.width = k.height = size; const g = k.getContext('2d'); g.fillStyle = a; g.fillRect(0, 0, size, size);
  const flower = (x, y, r) => { for (let i = 0; i < 8; i++) { g.save(); g.translate(x, y); g.rotate(i * Math.PI / 4); g.fillStyle = b; g.beginPath(); g.ellipse(0, -r * .62, r * .2, r * .38, 0, 0, 7); g.fill(); g.restore(); } g.strokeStyle = c; g.lineWidth = r * .1; for (const q of [.34, 1.08]) { g.beginPath(); g.arc(x, y, r * q, 0, 7); g.stroke(); } g.fillStyle = c; g.beginPath(); g.arc(x, y, r * .17, 0, 7); g.fill(); };
  const r = size * .22; for (const [x, y] of [[0, 0], [size, 0], [0, size], [size, size], [size / 2, size / 2]]) flower(x, y, r);
  g.fillStyle = c; for (const [x, y] of [[size / 2, 0], [0, size / 2], [size, size / 2], [size / 2, size]]) { g.save(); g.translate(x, y); g.rotate(Math.PI / 4); g.fillRect(-r * .22, -r * .22, r * .44, r * .44); g.restore(); }
  const t = new THREE.CanvasTexture(k); t.wrapS = t.wrapT = THREE.RepeatWrapping; t.colorSpace = THREE.SRGBColorSpace; return t;
}

/* Faces: brow height and tilt, eyelid, smile, mouth open, head tilt */
const FACE = { calm: [0, 0, .24, .25, 0, 0], smile: [.05, .05, .3, .8, .05, .06], joy: [.12, .1, .5, 1.15, .5, -.05], shock: [.24, .16, 0, -.35, .75, .02], cross: [-.09, -.34, .34, -.7, .02, -.05], bored: [-.02, -.06, .58, -.25, 0, .13], happy: [.08, .06, .42, 1, .1, .05] };

function seller(box) {
  const gl = new THREE.WebGLRenderer({ antialias: true, alpha: true }); let dpr = Math.min(devicePixelRatio || 1, 2); gl.setPixelRatio(dpr); gl.domElement.setAttribute('aria-hidden', 'true'); box.append(gl.domElement);
  const scene = new THREE.Scene(), cam = new THREE.PerspectiveCamera(30, 1, .1, 60); scene.add(new THREE.HemisphereLight('#fff', '#ff8f7a', 1.9)); const sun = new THREE.DirectionalLight('#fff3df', 2.6); sun.position.set(-3, 5, 6); scene.add(sun); const back = new THREE.DirectionalLight('#ff7db4', 1.6); back.position.set(5, 2, -3); scene.add(back);
  const ramp = new THREE.DataTexture(new Uint8Array([120, 120, 120, 255, 196, 196, 196, 255, 255, 255, 255, 255]), 3, 1); ramp.needsUpdate = true;
  const toon = (o) => new THREE.MeshToonMaterial({ gradientMap: ramp, ...o }), skin = toon({ color: '#8a4f33' }), deep = toon({ color: '#6d3a25' }), gold = new THREE.MeshStandardMaterial({ color: '#ffcf4a', metalness: .55, roughness: .3, emissive: '#7a4a00', emissiveIntensity: .35 });
  const mesh = (g, m, x = 0, y = 0, z = 0, p) => { const o = new THREE.Mesh(g, m); o.position.set(x, y, z); (p || scene).add(o); return o; }, ball = (r, m, x, y, z, sx, sy, sz, p) => { const o = mesh(new THREE.SphereGeometry(r, 36, 28), m, x, y, z, p); o.scale.set(sx, sy, sz); return o; };
  const cloth = ankara('#2036b8', '#ffb3d1', '#ffffff'), wrap = ankara('#ff5fa2', '#2036b8', '#fff4d6'); cloth.repeat.set(4, 3); wrap.repeat.set(2.2, 1.4);
  // body
  const body = new THREE.Group(); scene.add(body); ball(1, toon({ map: cloth }), 0, -1.75, 0, 1.75, 1.25, .95, body); ball(.62, toon({ map: cloth }), -1.42, -1.55, .1, 1, 1.15, .95, body); ball(.62, toon({ map: cloth }), 1.42, -1.55, .1, 1, 1.15, .95, body); mesh(new THREE.CylinderGeometry(.34, .42, .8, 24), deep, 0, -.72, -.02, body);
  for (let i = 0; i < 2; i++) { const n = mesh(new THREE.TorusGeometry(.5 + i * .13, .055, 10, 44), i ? gold : toon({ color: '#ff3b2f' }), 0, -.78 - i * .12, .12, body); n.rotation.x = 1.25; }
  // head
  const head = new THREE.Group(); head.position.y = .1; scene.add(head); ball(1, skin, 0, 0, 0, .86, 1, .84, head); ball(.52, skin, 0, -.52, .2, 1.1, .8, .98, head); for (const s of [-1, 1]) { ball(.3, skin, s * .42, -.24, .52, 1, .85, .8, head); ball(.15, skin, s * .85, -.06, 0, .6, 1.1, .8, head); mesh(new THREE.TorusGeometry(.19, .035, 10, 30), gold, s * .9, -.42, .05, head).rotation.y = .5 * s; }
  ball(.13, skin, 0, -.14, .86, 1.2, .95, 1, head); for (const s of [-1, 1]) ball(.075, skin, s * .105, -.17, .84, 1.2, .9, 1, head);
  // eyes
  const eyes = [], white = new THREE.MeshBasicMaterial({ color: '#fffdf7' }), dark = new THREE.MeshBasicMaterial({ color: '#24120c' }), shine = new THREE.MeshBasicMaterial({ color: '#fff' });
  for (const s of [-1, 1]) {
    const e = new THREE.Group(); e.position.set(s * .32, .1, .68); head.add(e); ball(.185, white, 0, 0, 0, 1.08, 1, .8, e); const look = new THREE.Group(); e.add(look); ball(.092, dark, 0, 0, .118, 1, 1, .5, look); ball(.026, shine, .032, .04, .166, 1, 1, .5, look);
    const lid = mesh(new THREE.SphereGeometry(.205, 32, 18, 0, Math.PI * 2, 0, Math.PI / 2), toon({ color: '#7a4029', side: THREE.DoubleSide }), 0, 0, 0, e); lid.scale.set(1.09, 1, .9); const brow = mesh(new THREE.CapsuleGeometry(.036, .3, 6, 14), dark, s * .33, .38, .79, head); brow.rotation.z = Math.PI / 2; eyes.push({ s, look, lid, brow });
  }
  // glasses that sit low, for looking over
  for (const s of [-1, 1]) { const r = mesh(new THREE.TorusGeometry(.2, .018, 8, 34), gold, s * .27, -.13, .93, head); r.rotation.y = s * .22; } const bridge = mesh(new THREE.TorusGeometry(.075, .018, 8, 16, Math.PI), gold, 0, -.11, .99, head); bridge.scale.y = .6;
  // mouth: a tube for the lips that bends, and a dark opening behind it
  const lip = new THREE.MeshToonMaterial({ gradientMap: ramp, color: '#c2263d' }), upper = mesh(new THREE.BufferGeometry(), lip, 0, 0, 0, head), lower = mesh(new THREE.BufferGeometry(), lip, 0, 0, 0, head), hole = ball(.2, new THREE.MeshBasicMaterial({ color: '#4a0d12' }), 0, -.5, .7, 1, .2, .2, head), teeth = ball(.16, white, 0, -.45, .73, 1, .2, .2, head);
  let lastMouth = ''; const mouth = (smile, open) => { const key = `${smile.toFixed(2)}${open.toFixed(2)}`; if (key === lastMouth) return; lastMouth = key; const w = .25 + .07 * Math.max(0, smile) - .05 * open, y = -.49, c = smile * .1; for (const [m, d] of [[upper, .02 + open * .06], [lower, -.02 - open * .17]]) { const pts = []; for (let i = -4; i <= 4; i++) { const u = i / 4, b = 1 - u * u; pts.push(new THREE.Vector3(u * w, y + c * u * u - c * .5 + d * b, .74 - .13 * u * u + .015 * b)); } m.geometry.dispose(); m.geometry = new THREE.TubeGeometry(new THREE.CatmullRomCurve3(pts), 20, m === upper ? .034 : .042, 8); } hole.position.set(0, y - c * .45 - open * .05, .68); hole.scale.set(w * 4.2, .06 + open * .62, .25); teeth.position.set(0, y - c * .4 + open * .02, .7); teeth.scale.set(w * 4.4, open > .1 ? .3 : .01, .22); };
  // gele: folds fanned round the head
  const gele = new THREE.Group(); gele.position.set(0, .82, -.14); head.add(gele); const gm = toon({ map: wrap, side: THREE.DoubleSide }), gm2 = toon({ color: '#ff5fa2', side: THREE.DoubleSide }); ball(.93, gm, 0, 0, .02, .98, .5, .96, gele);
  for (let i = 0; i < 9; i++) { const u = i / 8 - .5, f = mesh(new THREE.SphereGeometry(.6, 26, 18), i % 2 ? gm2 : gm, u * 1.5, .5 + .55 * Math.cos(u * 2.6), -.1 - Math.abs(u) * .25 + (i % 2) * .07, gele); f.scale.set(.27, 1.18 - Math.abs(u) * .35, .5); f.rotation.z = -u * 1.75; f.rotation.x = -.12; } const knot = ball(.24, gm2, .5, .06, .74, 1.2, .8, .7, gele); knot.rotation.z = .5;
  // hand with a raffia fan
  const arm = new THREE.Group(); arm.position.set(1.62, -1.75, .7); scene.add(arm); const fore = mesh(new THREE.CapsuleGeometry(.17, .75, 6, 18), skin, 0, .3, .1, arm); fore.rotation.z = -.1; const hand = new THREE.Group(); hand.position.set(-.04, .86, .15); arm.add(hand); ball(.2, skin, 0, 0, 0, 1, 1.1, .8, hand); for (let i = 0; i < 4; i++) ball(.062, skin, -.13 + i * .08, .1, .14, 1, 1.7, 1, hand); mesh(new THREE.CylinderGeometry(.03, .03, .5, 8), toon({ color: '#8c5a24' }), 0, .3, 0, hand); const fan = mesh(new THREE.CylinderGeometry(.46, .46, .03, 30), toon({ color: '#ffd98a' }), 0, .92, 0, hand); fan.rotation.x = Math.PI / 2; for (const r of [.36, .24, .12]) { const o = mesh(new THREE.TorusGeometry(r, .02, 6, 34), toon({ color: r === .24 ? '#2036b8' : '#e0281b' }), 0, .92, .02, hand); o.scale.z = .6; }
  // umbrella
  const top = new THREE.ConeGeometry(4.6, 1.5, 16, 1, true).toNonIndexed(), col = [], A = new THREE.Color('#e0281b'), W = new THREE.Color('#fff'); for (let i = 0; i < top.attributes.position.count; i++) { const c = Math.floor(i / 6) % 2 ? W : A; col.push(c.r, c.g, c.b); } top.setAttribute('color', new THREE.Float32BufferAttribute(col, 3)); const umb = mesh(top, new THREE.MeshBasicMaterial({ vertexColors: true, side: THREE.DoubleSide }), 0, 3.35, -.6);
  // scraps of cloth for a deal
  const bits = Array.from({ length: 70 }, (_, i) => { const m = mesh(new THREE.PlaneGeometry(.17, .24), new THREE.MeshBasicMaterial({ color: ['#2036b8', '#ff5fa2', '#fff', '#ffcf4a'][i % 4], side: THREE.DoubleSide }), 0, -9, 0); m.visible = false; return { m, v: new THREE.Vector3() }; });
  let want = FACE.calm, now = [...FACE.calm], talk = 0, aim = [0, 0], see = [0, 0], blink = 2, wave = 0, t = 0, party = 0;
  const size = () => { const w = box.clientWidth, h = box.clientHeight; if (!w || !h) return; gl.setSize(w, h, false); cam.aspect = w / h; const d = Math.max(8.6, 4.9 / (2 * Math.tan(cam.fov * Math.PI / 360) * cam.aspect)); cam.position.set(0, .15, d); cam.lookAt(0, .05, 0); cam.updateProjectionMatrix(); }; new ResizeObserver(size).observe(box); size();
  addEventListener('pointermove', (e) => { const b = box.getBoundingClientRect(); aim = [clamp((e.clientX - b.left - b.width / 2) / innerWidth * 2.4, -1, 1), clamp((e.clientY - b.top - b.height * .42) / innerHeight * 2.4, -1, 1)]; }, { passive: true });
  let seen = true; new IntersectionObserver(([e]) => { seen = e.isIntersecting; }).observe(box); let last = performance.now(), slow = 0;
  const go = (n) => {
    requestAnimationFrame(go); const dt = Math.min(.05, (n - last) / 1000); last = n; if (!seen || document.hidden) return; t += dt; const k = 1 - Math.exp(-dt * 9); now = now.map((v, i) => lerp(v, want[i], k)); see = see.map((v, i) => lerp(v, aim[i], 1 - Math.exp(-dt * 6))); if ((blink -= dt) < 0) blink = 2 + Math.random() * 3.2; const shut = blink < .13 ? 1 : 0, breathe = still ? 0 : Math.sin(t * 1.7);
    talk = Math.max(0, talk - dt); const flap = talk > 0 ? (.35 + .65 * Math.abs(Math.sin(t * 13) * Math.sin(t * 7.3))) * .8 : 0; mouth(now[3], Math.max(now[4] * (talk > 0 ? .5 : 1), flap));
    head.rotation.set(see[1] * .16 + (talk > 0 ? Math.sin(t * 6) * .025 : 0) - now[0] * .25, see[0] * .42, now[5] + (talk > 0 ? Math.sin(t * 4.1) * .03 : 0)); head.position.y = .1 + breathe * .018; body.position.y = breathe * .012; body.rotation.y = see[0] * .12;
    for (const e of eyes) { e.look.rotation.set(see[1] * .42, see[0] * .5, 0); e.lid.rotation.x = lerp(-1.05, 1.15, Math.max(shut, clamp(now[2]))); e.brow.position.y = .37 + now[0] * .55; e.brow.rotation.z = Math.PI / 2 + e.s * -now[1] * .9 + e.s * -.08; }
    wave = Math.max(0, wave - dt); arm.rotation.z = lerp(arm.rotation.z, wave > 0 ? .28 : 0, k); arm.position.y = lerp(arm.position.y, wave > 0 ? -1.2 : -1.75, k); hand.rotation.y = still ? 0 : Math.sin(t * (wave > 0 ? 15 : 4.4)) * (wave > 0 ? .75 : .5); hand.rotation.z = wave > 0 ? Math.sin(t * 9) * .3 : .1; umb.rotation.y = still ? 0 : Math.sin(t * .3) * .05;
    if (party > 0) { party -= dt; for (const b of bits) { b.v.y -= dt * 5.5; b.m.position.addScaledVector(b.v, dt); b.m.rotation.x += dt * 5; b.m.rotation.y += dt * 3; b.m.visible = party > 0; } }
    gl.render(scene, cam); slow = slow * .95 + (dt > .034 ? .05 : 0); if (slow > .6 && dpr > .8 && t > 2) { dpr *= .8; gl.setPixelRatio(dpr); size(); slow = 0; }
  };
  requestAnimationFrame(go);
  return { face: (f) => { want = FACE[f] || FACE.calm; if (f === 'shock') wave = 1.3; if (f === 'joy') wave = .8; }, talk: (s) => { talk = s; }, deal: () => { if (still) return; party = 3.4; for (const b of bits) { b.m.position.set((Math.random() - .5) * 2, -1.4, 1.5); b.v.set((Math.random() - .5) * 4.5, 4 + Math.random() * 4.5, Math.random()); } } };
}

function run() {
  let her = null; try { if (document.createElement('canvas').getContext('webgl2')) her = seller($('[data-face]')); } catch (e) { console.warn('No 3D seller:', e); her = null; } if (!her) root.classList.add('no-3d');
  let s = JSON.parse($('[data-state]').textContent), busy = false, voice = false, typing = 0, product = root.dataset; const slider = $('[data-slider]'), offer = $('[data-offer]'), say = $('[data-say]'), csrf = root.querySelector('[name=csrfmiddlewaretoken]').value;
  const speak = (text, face) => {
    clearInterval(typing); her?.face(face || 'calm'); say.setAttribute('aria-label', text); const words = document.createElement('span'); words.setAttribute('aria-hidden', 'true'); say.replaceChildren(words); let i = 0;
    if (voice && 'speechSynthesis' in window) { speechSynthesis.cancel(); const u = new SpeechSynthesisUtterance(text.replace(/₦([\d,]+)/g, (_, n) => `${n.replace(/,/g, '')} naira`)), all = speechSynthesis.getVoices(); u.voice = all.find((v) => v.lang === 'en-NG') || all.find((v) => /en-(ZA|KE|GB)/.test(v.lang)) || null; u.rate = 1.02; u.pitch = 1.1; speechSynthesis.speak(u); }
    if (still) { words.textContent = text; return; } her?.talk(text.length * .034 + .2); typing = setInterval(() => { words.textContent = text.slice(0, ++i); if (i >= text.length) clearInterval(typing); }, 30);
  };
  const dial = () => { offer.textContent = naira(+slider.value); slider.style.setProperty('--at', `${(slider.value - slider.min) / (slider.max - slider.min || 1) * 100}%`); $('[data-send]').textContent = `Offer ${naira(+slider.value)}`; };
  function draw(first) {
    const tag = $('[data-ask]'), was = tag.textContent, next = naira(s.deal || s.ask); if (was !== next) { tag.textContent = next; if (!first && !still) tag.parentElement.animate([{ transform: 'rotate(-3deg) scale(1.18)' }, { transform: 'rotate(3deg) scale(.97)' }, { transform: 'rotate(-3deg) scale(1)' }], { duration: 460, easing: 'ease-out' }); }
    $('[data-old]').hidden = (s.deal || s.ask) === s.price; $('[data-old]').textContent = naira(s.price); $('[data-each]').textContent = s.pieces > 1 ? `each, for ${s.pieces}` : ''; root.classList.toggle('sold', !!s.deal); $('[data-mood]').style.width = `${s.mood}%`; $('[data-moodword]').textContent = s.mood > 74 ? 'She likes you' : s.mood > 44 ? 'She is listening' : s.mood > 20 ? 'She is getting tired' : 'She is annoyed';
    slider.max = s.ask; slider.min = Math.round(s.price * .5 / s.step) * s.step; slider.step = s.step; if (first) slider.value = Math.max(s.best + s.step, Math.round(s.price * .72 / s.step) * s.step); else if (+slider.value <= s.best) slider.value = Math.min(s.ask, s.best + s.step); dial(); $('[data-talk]').hidden = !!s.deal; $('[data-won]').hidden = !s.deal;
    if (s.deal) { $('[data-saved]').textContent = s.saved > 0 ? `You saved ${naira(s.saved)}` : 'You paid full price'; $('[data-score]').textContent = s.saved <= 0 ? 'You said yes before she moved. Next time, price her.' : s.score >= 100 ? 'That is her lowest price. Nobody can beat you.' : `She could have gone down to ${naira(s.lowest)}. You got ${s.score}% of the way.`; $('[data-share]').dataset.text = `I priced ${product.name} from ${naira(s.price)} down to ${naira(s.deal)}. Madam Risi is tough. Can you beat ${s.score}%?`; }
  }
  async function send(text) {
    if (busy || !text.trim()) return; busy = true; root.classList.add('busy'); const me = $('[data-me]'); me.textContent = text; me.classList.remove('in'); void me.offsetWidth; me.classList.add('in');
    let d = null; try { const r = await fetch(product.url, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf, 'X-Requested-With': 'XMLHttpRequest' }, body: JSON.stringify({ text }) }); if (r.ok) d = await r.json(); } catch { d = null; }
    setTimeout(() => { busy = false; root.classList.remove('busy'); if (!d) { speak('The network is bad. Say it again, my dear.', 'bored'); return; } const had = s.deal; s = d.state; draw(); speak(d.say, d.face); if (s.deal && !had) her?.deal(); }, still ? 0 : 380);
  }
  slider.addEventListener('input', dial); $('[data-send]').addEventListener('click', () => send(naira(+slider.value))); root.querySelectorAll('[data-quick]').forEach((b) => b.addEventListener('click', () => send(b.dataset.quick)));
  $('[data-form]').addEventListener('submit', (e) => { e.preventDefault(); const i = $('[data-text]'); send(i.value); i.value = ''; });
  $('[data-voice]').addEventListener('click', (e) => { voice = !voice; const b = e.currentTarget; b.setAttribute('aria-pressed', voice); b.textContent = voice ? 'Voice on' : 'Voice off'; if (voice) speak(say.getAttribute('aria-label') || '', 'smile'); else speechSynthesis?.cancel(); });
  $('[data-share]').addEventListener('click', async (e) => { const b = e.currentTarget, d = { text: b.dataset.text, url: location.origin + product.page }; try { if (navigator.share) await navigator.share(d); else { await navigator.clipboard.writeText(`${d.text} ${d.url}`); b.textContent = 'Copied'; } } catch { /* closed */ } });
  draw(true); setTimeout(() => speak(product.opening, s.deal ? 'happy' : 'smile'), 500); window.stall = { send, get state() { return s; } };
}
if (root) run();
