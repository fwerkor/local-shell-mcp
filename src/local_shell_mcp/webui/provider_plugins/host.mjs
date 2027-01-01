// OpenCode V1/V2 provider adapter host.
// Run only with explicitly approved plugin code; this is not a sandbox.
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { resolve } from 'node:path';
import { Console } from 'node:console';
import { createV2 } from './v2.mjs';

const send = process.stdout.write.bind(process.stdout);
// Keep diagnostic output out of the RPC stream. Do not log plugin errors or
// answers: plugins may include sensitive fields in them.
globalThis.console = new Console(process.stderr, process.stderr);
const providers = new Map();
const config = { provider: Object.create(null) };
let initialized = false;
let v2;
let pendingAuthorization;
let currentAuth;
let currentProvider;
let activeRequest;
let failureStage;

// Never serialize a thrown value: even validation paths may contain user data.
function failureCode(error) {
  try {
    if (failureStage === 'pat_exchange') {
      if ([400, 401, 403].includes(error?.status)) return 'pat_rejected';
      if (typeof error?.message === 'string' && error.message.endsWith('PAT sign-in: could not determine user id'))
        return 'pat_profile';
      return failureStage;
    }
    if (error?.name === 'ZodError') return 'validation';
    const code = error?.cause?.code ?? error?.code;
    if (error?.name === 'TimeoutError' || ['ETIMEDOUT', 'UND_ERR_CONNECT_TIMEOUT',
        'UND_ERR_HEADERS_TIMEOUT', 'UND_ERR_BODY_TIMEOUT'].includes(code)) return 'timeout';
    if (['ECONNRESET', 'ECONNREFUSED', 'EPIPE', 'ENOTFOUND', 'EAI_AGAIN', 'ENETUNREACH',
         'EHOSTUNREACH', 'UND_ERR_SOCKET', 'ConnectionRefused', 'ConnectionClosed',
         'SocketError'].includes(code)) return 'network';
  } catch {
    // A plugin can throw an object with throwing property getters.
  }
  return failureStage;
}

const client = Object.freeze({
  auth: Object.freeze({
    async set({path, body}) {
      if (!currentProvider || path?.id !== currentProvider || !currentAuth) fail();
      currentAuth = validAuth(body);
      await frame({id: activeRequest, event: 'auth', auth: currentAuth});
      return {data: true};
    },
  }),
  config: {async get() { return {data: config}; }},
  app: {async log() { return {data: undefined}; }},
  tui: {async showToast() { return {data: undefined}; }},
});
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
  return { id, name: text(provider.name, id), models, methods: methods(providers.get(id)), ...(v2 ? {version: 2} : {needsCatalog: provider.models === undefined}) };
}

async function init({ entry, storage }) {
  if (initialized || typeof entry !== 'string') fail();
  initialized = true;
  const module = await import(pathToFileURL(resolve(entry)).href);
  if (typeof module.default?.setup === 'function' && typeof module.default?.id === 'string') {
    v2 = await createV2(module.default, storage);
    for (const id of v2.ids()) {
      config.provider[id] = v2.catalog(id);
      providers.set(id, v2.hooks(id));
    }
    return [...providers.keys()].map(id => modelCatalog(id));
  }
  const exports = module.default?.server ? [module.default.server] : Object.values(module).map(value => typeof value === 'function' ? value : value?.server).filter(value => typeof value === 'function');
  for (const plugin of new Set(exports)) {
    // No live LSM controller, filesystem API, credentials, or session is passed.
    const hooks = await plugin({ client, directory: process.cwd(), worktree: process.cwd(), project: { id: "lsm", worktree: process.cwd() } });
    await hooks?.config?.(config);
    const id = hooks?.auth?.provider;
    if (typeof id === 'string' && id && Array.isArray(hooks.auth.methods)) {
      providers.set(id, hooks);
    }
  }
  return [...providers.keys()].map(id => modelCatalog(id));
}

// Only seed missing V1 sources. Never override a plugin's own model catalog,
// including an explicitly empty one, or change V2's source contract.
function seedCatalog({sources}) {
  if (!initialized || v2 || !sources || typeof sources !== 'object') fail();
  for (const [id, source] of Object.entries(sources)) {
    if (!providers.has(id) || config.provider[id]?.models !== undefined) continue;
    config.provider[id] = {...source, ...config.provider[id]};
  }
  return [...providers.keys()].map(id => modelCatalog(id));
}

function getPrompts({ provider, method }) {
  const selected = providers.get(provider)?.auth?.methods?.[method];
  if (!selected || !Number.isInteger(method) || !['api', 'oauth'].includes(selected.type)) fail();
  return selected.prompts ?? [];
}

async function visible(prompt, answers) {
  if (prompt.whenAll) {
    for (const condition of prompt.whenAll) {
      if (!Object.hasOwn(answers, condition.key)) return false;
      const value = answers[condition.key];
      const equal = Array.isArray(value) ? value.includes(condition.value) : value === condition.value;
      if (condition.op === 'eq' && !equal) return false;
      if (condition.op === 'neq' && equal) return false;
      if (!['eq', 'neq'].includes(condition.op)) fail();
    }
  }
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
    if (!['text', 'password', 'select', 'multiselect'].includes(prompt.type) || typeof prompt.key !== 'string') fail();
    if (!await visible(prompt, answers)) continue;
    const question = {
      type: prompt.type, key: prompt.key, message: text(prompt.message),
      placeholder: text(prompt.placeholder),
      ...(prompt.default !== undefined ? {default: prompt.default} : {}),
      ...(prompt.optional ? {optional: true} : {}),
      ...(['select', 'multiselect'].includes(prompt.type) ? { options: (prompt.options ?? []).map(option => ({
        label: text(option.label), value: text(option.value), hint: text(option.hint),
      })) } : {}),
    };
    if (!Object.hasOwn(input, prompt.key) && !prompt.hidden) return { question };
    const answer = input[prompt.key] ?? prompt.default ?? (prompt.type === 'multiselect' ? [] : '');
    if (!answer && prompt.optional) continue;
    const allowed = value => typeof value === 'string' && value.length <= 16384 &&
      (!question.options || question.options.some(option => option.value === value));
    if (prompt.type === 'multiselect'
      ? !Array.isArray(answer) || answer.length > 256 || !answer.every(allowed)
      : !allowed(answer)) {
      return { question, invalid: true };
    }
    if (typeof prompt.validate === 'function' && await prompt.validate(answer)) {
      return { question, invalid: true };
    }
    answers[prompt.key] = prompt.convert ? prompt.convert(answer) : answer;
  }
  return collect ? { complete: true, answers } : { complete: true };
}

function validAuth(auth) {
  if (!auth || typeof auth !== 'object' || Array.isArray(auth)) fail();
  if (auth.type === 'api') {
    if (typeof auth.key !== 'string' || !auth.key || auth.key.length > 16384) fail();
  } else if (auth.type === 'oauth') {
    if (typeof auth.access !== 'string' || !auth.access || typeof auth.refresh !== 'string' ||
        !Number.isFinite(auth.expires) || auth.expires < 0) fail();
  } else fail();
  if (JSON.stringify(auth).length > 65536) fail();
  return auth;
}

function setAuthScope(params) {
  if (!providers.has(params.provider)) fail();
  currentProvider = params.provider;
  currentAuth = validAuth(params.auth);
  return currentAuth;
}

function successAuth(result, provider) {
  if (result?.type !== 'success' || (result.provider && result.provider !== provider)) fail();
  const {type, provider: ignored, ...data} = result;
  return validAuth({...data, type: typeof data.key === 'string' ? 'api' : 'oauth'});
}

async function authorize(params) {
  const selected = providers.get(params.provider)?.auth?.methods?.[params.method];
  if (selected?.type !== 'oauth' || pendingAuthorization) fail();
  const completed = await nextPrompt(params, true);
  if (!completed.complete) fail();
  const pat = ['qoder', 'qoder-cn'].includes(params.provider) && Object.hasOwn(completed.answers, 'pat');
  if (pat) completed.answers.pat = String(completed.answers.pat).trim();
  const authorization = await selected.authorize(selected.prompts?.length ? completed.answers : undefined);
  if (!authorization || typeof authorization.callback !== 'function' || !['code', 'auto'].includes(authorization.method)) fail();
  const url = new URL(authorization.url);
  if (url.protocol !== 'https:' || url.username || url.password) fail();
  pendingAuthorization = {provider: params.provider, authorization, pat};
  return {url: url.href, instructions: text(authorization.instructions), method: authorization.method};
}

async function callback(params) {
  const pending = pendingAuthorization;
  pendingAuthorization = undefined;
  if (!pending) fail();
  const code = pending.authorization.method === 'code' ? params.code : undefined;
  if (pending.authorization.method === 'code' && (typeof code !== 'string' || !code || code.length > 16384)) fail();
  if (pending.pat) failureStage = 'pat_exchange';
  return successAuth(await pending.authorization.callback(code), pending.provider);
}

async function refreshAuth(params) {
  const auth = setAuthScope(params);
  const hook = providers.get(params.provider).auth;
  if (auth.type === 'oauth' && auth.expires > 0 && auth.expires <= Date.now() + (hook.refreshLead ?? 300000) && hook.refresh) {
    const updated = await hook.refresh(auth, config.provider[params.provider] ?? {});
    if (updated) {
      currentAuth = validAuth({...auth, ...updated, type: 'oauth'});
      await frame({id: activeRequest, event: 'auth', auth: currentAuth});
    }
  }
  return currentAuth;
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
  await refreshAuth(params);
  const hooks = providers.get(params.provider);
  const provider = config.provider[params.provider] ?? {};
  const options = await hooks.auth.loader?.(async () => currentAuth, provider, params) ?? {};
  return {auth: currentAuth, hooks, provider, options};
}

async function discover(params) {
  const {auth, hooks, provider, options} = await loaded(params);
  const models = await hooks.provider?.models?.(provider, {auth});
  return modelCatalog(params.provider, models, v2 ? undefined : options.baseURL);
}

async function refreshCredentials(params) {
  // Invoke the ordinary authentication hooks without a model request.
  await loaded(params);
  return null;
}

async function usage(params) {
  await refreshAuth(params);
  const hook = providers.get(params.provider).auth.usage;
  return hook ? await hook(async () => currentAuth) : null;
}

function endpoint(value) {
  const url = new URL(value);
  if (url.username || url.password || url.hash || (url.protocol !== 'https:' &&
      !(url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)))) fail();
  return url;
}

async function streamFetch(params, id) {
  failureStage = 'loader';
  const {auth, options} = await loaded(params);
  failureStage = 'request';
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
  const key = options.apiKey ?? (auth.type === "api" ? auth.key : undefined);
  for (const name of ['authorization', 'x-api-key', 'x-goog-api-key']) headers.delete(name);
  const keyHeader = params.protocol === 'anthropic' ? 'x-api-key' :
    params.protocol === 'google' ? 'x-goog-api-key' : 'authorization';
  if (key) headers.set(keyHeader, keyHeader === 'authorization' ? 'Bearer ' + key : key);
  if (auth.type === 'oauth' && !options.fetch && !key) fail();
  for (const [name, value] of new Headers(options.headers)) headers.set(name, value);
  const body = {...JSON.parse(params.body), ...options.body};
  if (params.disableReasoning) {
    if (params.protocol === 'openai') {
      if (url.hostname === 'openrouter.ai') body.reasoning = {effort: 'none'};
      else if (url.hostname === 'api.deepseek.com') body.thinking = {type: 'disabled'};
      else body.reasoning_effort = 'none';
    } else if (params.protocol === 'openai-responses') {
      body.reasoning = {effort: 'none'};
    } else if (params.protocol === 'anthropic') {
      body.thinking = {type: 'disabled'};
    } else if (params.protocol === 'google') {
      body.generationConfig = {...body.generationConfig, thinkingConfig: {thinkingBudget: 0}};
    }
  }
  if (params.protocol !== 'google') body.model = params.wireModel;
  failureStage = 'fetch';
  const response = await (options.fetch ?? globalThis.fetch)(url.href, {
    method: 'POST', headers, body: JSON.stringify(body), redirect: 'error',
  });
  failureStage = 'response';
  if (!(response instanceof Response)) fail();
  await frame({id, event: 'head', status: response.status, headers: [...response.headers]});
  failureStage = 'stream';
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

const handlers = { init, seedCatalog, providers: () => [...providers.keys()].map(id => modelCatalog(id)), prompt: nextPrompt, validate: nextPrompt, apiKey, authorize, callback, discover, usage, refreshCredentials, fetch: streamFetch };
for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  let id = null;
  failureStage = 'operation';
  try {
    const request = JSON.parse(line);
    id = request.id ?? null;
    activeRequest = id;
    currentAuth = undefined;
    currentProvider = undefined;
    if (!Object.hasOwn(handlers, request.method)) fail();
    const result = request.method === 'fetch' ? await streamFetch(request.params ?? {}, id) : await handlers[request.method](request.params ?? {});
    await frame({ id, result });
  } catch (error) {
    await frame({ id, error: { code: failureCode(error) } });
  }
}

if (v2) await v2.close();
