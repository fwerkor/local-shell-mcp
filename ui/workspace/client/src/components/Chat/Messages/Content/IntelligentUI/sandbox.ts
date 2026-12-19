// Model output never enters the host DOM or the bootstrap markup. The frame
// gets one private port after loading and no same-origin, popup or form grants.
export const MAX_SOURCE = 128 * 1024;
export const MAX_STATE = 8192;
export const MAX_DRAFT = 4000;

const style = `
:root { color-scheme: light dark; font: 15px/1.5 system-ui,sans-serif; --accent:#0d9488;
  --line:color-mix(in srgb,currentColor 16%,transparent); --soft:color-mix(in srgb,currentColor 5%,transparent) }
* { box-sizing:border-box }
body { margin:0; overflow-wrap:anywhere; color:light-dark(#20252b,#e5e7eb); accent-color:var(--accent) }
main { display:flow-root; padding:14px }
main>:first-child { margin-top:0 } main>:last-child { margin-bottom:0 }
input,button,select,textarea { max-width:100%; font:inherit; color:inherit }
button,select,textarea,input:not([type=range],[type=radio],[type=checkbox]) {
  border:1px solid var(--line); background:var(--soft); border-radius:10px; padding:7px 12px }
button { cursor:pointer } button:hover,button[aria-pressed=true] { border-color:var(--accent) }
input[type=range] { width:100% } label { display:block; margin-block:6px }
output { font-variant-numeric:tabular-nums; font-weight:600 }
svg,canvas,img { max-width:100% } :focus-visible { outline:2px solid var(--accent);outline-offset:2px }
@media(prefers-reduced-motion:reduce){ *{animation-duration:.01ms!important;transition-duration:.01ms!important} }
`;

// Executed only inside srcdoc. Keep this closure self-contained across bundling.
const bootstrap = String.raw`
(() => {
  const nonce = document.currentScript.nonce;
  const root = document.querySelector('main');
  const connect = event => {
    if (event.source !== parent || !event.ports[0]) return;
    removeEventListener('message', connect);
    const port = event.ports[0];
    const send = (kind, value) => port.postMessage({kind, value});
    let active = false;
    let state = null;
    let lastSaved = '';
    const controls = () => root.querySelectorAll('input[id]:is([type=checkbox],[type=radio],[type=range]),select[id]');
    const toggle = node => node.type === 'checkbox' || node.type === 'radio';
    const save = () => {
      if (!active) return;
      const fields = Array.from(controls(), node => [node.id, toggle(node) ? node.checked : node.value]);
      const value = JSON.stringify({fields, state});
      if (value !== lastSaved && value.length <= ${MAX_STATE}) {
        send('save', value);
        lastSaved = value;
      }
    };
    let saveTimer = null;
    let lastWrite = -Infinity;
    const scheduleSave = () => {
      const delay = 100 - (performance.now() - lastWrite);
      if (delay <= 0) { lastWrite = performance.now(); save(); }
      else if (saveTimer === null) {
        saveTimer = setTimeout(() => { saveTimer = null; lastWrite = performance.now(); save(); }, delay);
      }
    };
    const fail = message => send('error', String(message).slice(0,300));
    addEventListener('error', e => fail(e.message));
    addEventListener('unhandledrejection', e => fail(e.reason));
    addEventListener('submit', e => e.preventDefault(), true);
    addEventListener('click', e => {
      if (e.target.closest?.('a,area')) e.preventDefault();
    }, true);
    document.addEventListener('change', save, true);
    new ResizeObserver(() => send('height', Math.ceil(root.getBoundingClientRect().height))).observe(root);
    port.onmessage = ({data}) => {
      if (active) return;
      document.documentElement.style.colorScheme = data.dark ? 'dark' : 'light';
      const template = document.createElement('template');
      template.innerHTML = data.source;
      const nodes = template.content;
      const scripts = Array.from(nodes.querySelectorAll('script:not([src])'))
        .filter(s => !s.type || /^(application|text)\/javascript$|^module$/i.test(s.type));
      nodes.querySelectorAll('base,meta,link,iframe,frame,object,embed,script,title,input[type=file],input[type=password]').forEach(n => n.remove());
      nodes.querySelectorAll('[autofocus],[contenteditable]').forEach(n => {
        n.removeAttribute('autofocus'); n.removeAttribute('contenteditable');
      });
      root.inert = !data.run;
      root.replaceChildren(nodes);
      if (!data.run) return;
      active = true;
      let fields = new Map();
      try {
        const saved = JSON.parse(data.saved);
        fields = new Map(saved.fields);
        state = saved.state ?? null;
      } catch {}
      for (const node of controls()) {
        if (!fields.has(node.id)) continue;
        if (toggle(node)) node.checked = fields.get(node.id) === true;
        else node.value = fields.get(node.id);
      }
      Object.defineProperty(window, 'lsm', { value: Object.freeze({
        get state() { return state; },
        save(value) { state = value; scheduleSave(); },
        reply(text) { if (typeof text === 'string') send('draft', text.slice(0,${MAX_DRAFT})); }
      }) });
      for (const original of scripts) {
        const script = document.createElement('script');
        script.nonce = nonce;
        if (original.type === 'module') script.type = 'module';
        script.textContent = original.textContent;
        document.body.appendChild(script);
      }
    };
  };
  addEventListener('message', connect);
})();
`;

export function frameDocument() {
  const nonce = Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) =>
    n.toString(16).padStart(2, '0'),
  ).join('');
  const policy = [
    "default-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "connect-src 'none'",
    "frame-src 'none'",
    "worker-src 'none'",
    "object-src 'none'",
    "script-src-attr 'none'",
    "script-src 'nonce-" + nonce + "'",
    "style-src 'unsafe-inline'",
    'img-src data: blob:',
    'media-src data: blob:',
  ].join('; ');
  return `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${policy}">
<meta name="referrer" content="no-referrer"><style>${style}</style></head>
<body><main></main><script nonce="${nonce}">${bootstrap}</script></body></html>`;
}
