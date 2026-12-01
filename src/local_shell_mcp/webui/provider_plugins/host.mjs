// OpenCode v1 provider metadata and authentication prompt adapter.
// Run only with explicitly approved plugin code; this is not a sandbox.
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { resolve } from 'node:path';
import { Console } from 'node:console';

const send = process.stdout.write.bind(process.stdout);
// Keep diagnostic output out of the RPC stream. Do not log plugin errors or
// answers: plugins may include sensitive fields in them.
globalThis.console = new Console(process.stderr, process.stderr);
const providers = new Map();
const config = { provider: Object.create(null) };
let initialized = false;
const text = (value, fallback = '') => typeof value === 'string' ? value : fallback;
const fail = () => { throw new Error('Invalid provider plugin request'); };

function methods(hooks) {
  return (hooks.auth?.methods ?? []).map((method, index) => ({
    index, type: method.type, label: text(method.label),
    placeholder: text(method.placeholder),
  })).filter(method => ['api', 'oauth'].includes(method.type));
}

function modelCatalog(id, catalog, baseURL) {
  const provider = config.provider[id] ?? {};
  const models = Object.entries(catalog ?? provider.models ?? {}).map(([key, model]) => ({
    id: key, apiId: text(model.api?.id, text(model.id, key)), name: text(model.name, key),
    npm: text(model.api?.npm, text(model.provider?.npm, text(provider.npm))),
    api: text(baseURL, text(model.api?.url, text(model.provider?.api, text(provider.api)))),
    context: model.limit?.context,
    output: model.limit?.output,
    status: model.status,
  })).filter(model => model.status !== 'deprecated');
  return { id, name: text(provider.name, id), models, methods: methods(providers.get(id)) };
}

async function init({ entry }) {
  if (initialized || typeof entry !== 'string') fail();
  initialized = true;
  const module = await import(pathToFileURL(resolve(entry)).href);
  const exports = module.default?.server ? [module.default.server] : Object.values(module).map(value => typeof value === 'function' ? value : value?.server).filter(value => typeof value === 'function');
  for (const plugin of new Set(exports)) {
    // No live LSM controller, filesystem API, credentials, or session is passed.
    const hooks = await plugin({ client: Object.freeze({}) });
    await hooks?.config?.(config);
    const id = hooks?.auth?.provider;
    if (typeof id === 'string' && id && Array.isArray(hooks.auth.methods)) {
      providers.set(id, hooks);
    }
  }
  return [...providers.keys()].map(id => modelCatalog(id));
}

function getPrompts({ provider, method }) {
  const selected = providers.get(provider)?.auth?.methods?.[method];
  if (!selected || !Number.isInteger(method) || !['api', 'oauth'].includes(selected.type)) fail();
  return selected.prompts ?? [];
}

async function visible(prompt, answers) {
  const when = prompt.when;
  if (when) {
    if (when.op === 'eq' && answers[when.key] !== when.value) return false;
    if (when.op === 'neq' && answers[when.key] === when.value) return false;
    if (!['eq', 'neq'].includes(when.op)) fail();
  }
  return typeof prompt.condition !== 'function' || Boolean(await prompt.condition(answers));
}

async function nextPrompt(params, collect = false) {
  const input = params.answers ?? {};
  if (!input || typeof input !== 'object' || Array.isArray(input)) fail();
  const answers = Object.create(null);
  // Walk in declaration order; hidden or out-of-order answers never affect
  // subsequent conditions, even when supplied by a stale browser form.
  for (const prompt of getPrompts(params)) {
    if (!['text', 'password', 'select'].includes(prompt.type) || typeof prompt.key !== 'string') fail();
    if (!await visible(prompt, answers)) continue;
    const question = {
      type: prompt.type, key: prompt.key, message: text(prompt.message),
      placeholder: text(prompt.placeholder),
      ...(prompt.type === 'select' ? { options: (prompt.options ?? []).map(option => ({
        label: text(option.label), value: text(option.value), hint: text(option.hint),
      })) } : {}),
    };
    if (!Object.hasOwn(input, prompt.key)) return { question };
    const answer = input[prompt.key];
    if (typeof answer !== 'string' || answer.length > 16384 || (question.options && !question.options.some(option => option.value === answer))) {
      return { question, invalid: true };
    }
    if (typeof prompt.validate === 'function' && await prompt.validate(answer)) {
      return { question, invalid: true };
    }
    answers[prompt.key] = answer;
  }
  return collect ? { complete: true, answers } : { complete: true };
}

function apiAuth(params) {
  const auth = params.auth;
  if (auth?.type !== 'api' || typeof auth.key !== 'string' || !auth.key || auth.key.length > 16384) fail();
  if (!providers.has(params.provider)) fail();
  return auth;
}

async function apiKey(params) {
  const selected = providers.get(params.provider)?.auth?.methods?.[params.method];
  if (selected?.type !== 'api') fail();
  const completed = await nextPrompt(params, true);
  if (!completed.complete) fail();
  if (typeof params.key !== 'string' || !params.key || params.key.length > 16384) fail();
  // Plugins may validate/exchange a key, but this path only accepts API-key auth.
  const result = selected.authorize
    ? await selected.authorize({...completed.answers, key: params.key})
    : {type: 'success', key: params.key, metadata: completed.answers};
  if (result?.type !== 'success' || typeof result.key !== 'string' || !result.key || result.provider) fail();
  return {type: 'api', key: result.key, metadata: result.metadata ?? completed.answers};
}

async function loaded(params) {
  const auth = apiAuth(params);
  const hooks = providers.get(params.provider);
  const provider = config.provider[params.provider] ?? {};
  const options = await hooks.auth.loader?.(async () => auth, provider) ?? {};
  return {auth, hooks, provider, options};
}

async function discover(params) {
  const {auth, hooks, provider, options} = await loaded(params);
  const models = await hooks.provider?.models?.(provider, {auth});
  return modelCatalog(params.provider, models, options.baseURL);
}

async function usage(params) {
  const auth = apiAuth(params);
  const hook = providers.get(params.provider).auth.usage;
  return hook ? await hook(async () => auth) : null;
}

function endpoint(value) {
  const url = new URL(value);
  if (url.username || url.password || url.hash || (url.protocol !== 'https:' &&
      !(url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)))) fail();
  return url;
}

async function streamFetch(params, id) {
  const {auth, options} = await loaded(params);
  const url = endpoint(params.url);
  // The catalog endpoint is authoritative. If the loader changes it, require
  // explicit model refresh instead of forwarding a key to an unexpected URL.
  if (options.baseURL) {
    const base = endpoint(options.baseURL);
    if (base.origin !== url.origin || !url.pathname.startsWith(base.pathname.replace(/\/$/, '') + '/')) fail();
  }
  if (params.httpMethod !== 'POST') fail();
  const headers = new Headers(params.headers);
  for (const name of ['host', 'content-length', 'connection', 'transfer-encoding', 'accept-encoding']) headers.delete(name);
  const key = options.apiKey ?? auth.key;
  for (const name of ['authorization', 'x-api-key', 'x-goog-api-key']) headers.delete(name);
  const keyHeader = params.protocol === 'anthropic' ? 'x-api-key' :
    params.protocol === 'google' ? 'x-goog-api-key' : 'authorization';
  headers.set(keyHeader, keyHeader === 'authorization' ? 'Bearer ' + key : key);
  for (const [name, value] of new Headers(options.headers)) headers.set(name, value);
  const body = JSON.parse(params.body);
  if (params.protocol !== 'google') body.model = params.wireModel;
  const response = await (options.fetch ?? globalThis.fetch)(url.href, {
    method: 'POST', headers, body: JSON.stringify(body), redirect: 'error',
  });
  if (!(response instanceof Response)) fail();
  await frame({id, event: 'head', status: response.status, headers: [...response.headers]});
  if (response.body) {
    for await (const chunk of response.body) {
      // Bound line size and honor pipe backpressure.
      for (let start = 0; start < chunk.byteLength; start += 32768) {
        await frame({id, event: 'chunk', data: Buffer.from(chunk.subarray(start, start + 32768)).toString('base64')});
      }
    }
  }
  return null;
}

function frame(value) {
  return new Promise((resolve, reject) => send(JSON.stringify(value) + '\n', error => error ? reject(error) : resolve()));
}

const handlers = { init, providers: () => [...providers.keys()].map(id => modelCatalog(id)), prompt: nextPrompt, validate: nextPrompt, apiKey, discover, usage, fetch: streamFetch };
for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  let id = null;
  try {
    const request = JSON.parse(line);
    id = request.id ?? null;
    if (!Object.hasOwn(handlers, request.method)) fail();
    const result = request.method === 'fetch' ? await streamFetch(request.params ?? {}, id) : await handlers[request.method](request.params ?? {});
    await frame({ id, result });
  } catch {
    await frame({ id, error: { message: 'Provider plugin operation failed' } });
  }
}
