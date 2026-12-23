// Adapter for the OpenCode V2 Promise provider API, not the full Agent API.
// The host owns credentials, protocol codecs and the actual conversation.
import { createHash, randomUUID } from 'node:crypto';
import { mkdir, readFile, writeFile, rename, unlink, readdir } from 'node:fs/promises';
import { join } from 'node:path';

const clone = value => structuredClone(value);
const fail = (message) => { throw new Error(message); };
const defaultModel = (providerID, id) => ({
  providerID, id, modelID: id, name: id, enabled: true, status: 'active',
  capabilities: { tools: true, input: ['text', 'image'], output: ['text'] },
  variants: [], cost: [], time: { released: 0 },
  // Do not invent context limits for unknown models.
  limit: {},
});
const defaultProvider = (id) => ({id, name: id, activation: 'auto', package: ''});
const sdkPackages = new Map([
  ['@opencode/ai/providers/openai-compatible', '@ai-sdk/openai-compatible'],
  ['@opencode/ai/providers/openai-compatible/responses', '@ai-sdk/openai'],
  ['@opencode/ai/providers/openai-compatible-responses', '@ai-sdk/openai'],
  ['@opencode/ai/providers/openai/responses', '@ai-sdk/openai'],
  ['@opencode/ai/providers/openai/chat', '@ai-sdk/openai-compatible'],
  ['@opencode/ai/providers/anthropic-compatible', '@ai-sdk/anthropic'],
  ['@opencode/ai/providers/openai', '@ai-sdk/openai'],
  ['@opencode/ai/providers/anthropic', '@ai-sdk/anthropic'],
  ['@opencode/ai/providers/google', '@ai-sdk/google'],
]);
function sdk(name) {
  if (!name?.startsWith('aisdk:')) return sdkPackages.get(name) ?? name;
  // Only strip explicit SDK versions. Channel validation still checks the package.
  return name.slice(6).replace(/^(@ai-sdk\/[\w-]+)@(?:\d+\.\d+\.\d+|ai-v\d+)$/, '$1');
}
function modelBase(provider, model) {
  return model?.settings?.baseURL ?? provider.settings?.baseURL ?? ({
    '@opencode/ai/providers/openai': 'https://api.openai.com/v1',
    '@opencode/ai/providers/openai/responses': 'https://api.openai.com/v1',
    '@opencode/ai/providers/openai/chat': 'https://api.openai.com/v1',
    '@opencode/ai/providers/anthropic': 'https://api.anthropic.com/v1',
    '@opencode/ai/providers/google': 'https://generativelanguage.googleapis.com/v1beta',
  })[model?.package ?? provider.package];
}
function recordModels(info, models) {
  return new Map(models.map(model => [model.id, {...defaultModel(info.id, model.id), ...clone(model), providerID: info.id}]));
}

function storage(directory) {
  const memory = new Map();
  const keyPath = (key) => {
    if (typeof key !== 'string' || key.length > 1024) fail('Invalid storage key');
    return directory && join(directory, createHash('sha256').update(key).digest('hex') + '.json');
  };
  async function get(key) {
    const path = keyPath(key);
    if (!path) return memory.get(key);
    try { return JSON.parse(await readFile(path, 'utf8')).value; }
    catch (error) { if (error.code === 'ENOENT') return undefined; throw error; }
  }
  return {
    get,
    async set(key, value) {
      const path = keyPath(key);
      const raw = JSON.stringify({key, value});
      if (raw.length > 1024 * 1024 || value === undefined) fail('Invalid storage value');
      if (!path) { memory.set(key, clone(value)); return; }
      await mkdir(directory, {recursive: true, mode: 0o700});
      const temporary = path + '.' + randomUUID();
      try {
        await writeFile(temporary, raw, {mode: 0o600, flag: 'wx'});
        await rename(temporary, path);
      } finally { await unlink(temporary).catch(() => {}); }
    },
    async remove(key) {
      const path = keyPath(key);
      if (!path) { memory.delete(key); return; }
      try { await unlink(path); } catch (error) { if (error.code !== 'ENOENT') throw error; }
    },
    async scan({prefix = '', after, limit = 100} = {}) {
      const entries = [];
      if (!directory) {
        for (const [key, value] of memory) entries.push({key, value: clone(value)});
      } else {
        let files;
        try { files = await readdir(directory); }
        catch (error) { if (error.code !== 'ENOENT') throw error; files = []; }
        for (const file of files.filter(name => /^[a-f0-9]{64}\.json$/.test(name))) {
          try { entries.push(JSON.parse(await readFile(join(directory, file), 'utf8'))); }
          catch (error) { if (error.code !== 'ENOENT') throw error; }
        }
      }
      const sorted = entries.filter(item => item.key.startsWith(prefix) && (after === undefined || item.key > after))
        .sort((a, b) => a.key < b.key ? -1 : a.key > b.key ? 1 : 0);
      const count = Math.max(1, Math.min(1000, Number(limit) || 100));
      const page = sorted.slice(0, count);
      return {entries: page, ...(sorted.length > count ? {next: page.at(-1).key} : {})};
    },
  };
}

function registration(list, item) {
  list.push(item);
  return {async dispose() { const index = list.indexOf(item); if (index !== -1) list.splice(index, 1); }};
}
function replay(list, editor) {
  for (const callback of list) {
    const result = callback(editor);
    if (result && typeof result.then === 'function') fail('Transforms must be synchronous');
  }
}
function formPrompts(form = []) {
  return form.map(field => {
    if (!['string', 'password', 'number', 'integer', 'boolean', 'multiselect'].includes(field.type))
      fail('Unsupported V2 integration form field');
    const options = field.type === 'boolean'
      ? [{label: 'True', value: 'true'}, {label: 'False', value: 'false'}]
      : field.options?.map(option => ({label: option.label, value: option.value, hint: option.description}));
    const convert = (value) => field.type === 'boolean' ? value === 'true'
      : ['number', 'integer'].includes(field.type) ? Number(value) : value;
    return {
      key: field.key, type: field.type === 'password' || field.secret || (field.type === 'string' && field.key === 'pat')
        ? 'password' : field.type === 'multiselect' ? 'multiselect' : options && !field.custom ? 'select' : 'text',
      message: field.title ?? field.key, placeholder: field.placeholder ?? '',
      options, default: field.default === undefined ? undefined : field.type === 'multiselect' ? field.default : String(field.default),
      hidden: field.hidden === true, optional: field.required !== true,
      convert, whenAll: field.when,
      validate(value) {
        if (field.type === 'multiselect') {
          if (!Array.isArray(value) || new Set(value).size !== value.length ||
              value.length < (field.minItems ?? (field.required ? 1 : 0)) ||
              value.length > (field.maxItems ?? Infinity)) return 'Invalid selection';
          return;
        }
        if (!value && field.required !== true) return;
        const converted = convert(value);
        if (field.type === 'number' || field.type === 'integer') {
          if (!value.trim() || !Number.isFinite(converted) || (field.type === 'integer' && !Number.isInteger(converted)) ||
              converted < (field.minimum ?? -Infinity) || converted > (field.maximum ?? Infinity)) return 'Invalid number';
        }
        if (field.type === 'string' || field.type === 'password') {
          if (value.length < (field.minLength ?? 0) || value.length > (field.maxLength ?? Infinity) ||
              (field.pattern && !new RegExp(field.pattern).test(value))) return 'Invalid string';
        }
      },
    };
  });
}

export async function createV2(definition, storageDirectory) {
  const durable = storage(storageDirectory);
  let cleanup, catalogReady;
  let records, integrations, methods, candidates, hookList, activeAuth, activeIntegration, defaultSelection;
  let transforms;
  const connection = () => activeAuth && ({
    type: 'credential', id: 'cred_lsm', label: 'LSM',
    method: activeAuth.type === 'api' ? 'key' : 'oauth',
  });
  const credential = () => activeAuth && {...activeAuth, type: activeAuth.type === 'api' ? 'key' : 'oauth'};
  function providerEditor() {
    return {
      list: () => [...records.values()].map(clone),
      get: id => records.has(id) ? clone(records.get(id)) : undefined,
      add({info, models, sourceConnection}) {
        if (!info?.id || !Array.isArray(models)) fail('Invalid provider definition');
        if (sourceConnection && (!connection() || sourceConnection.id !== connection().id ||
            (info.integrationID ?? info.id) !== activeIntegration)) return;
        records.set(info.id, {provider: clone(info), models: recordModels(info, models), sourceConnection});
      },
      update(id, update) {
        const record = records.get(id) ?? {provider: defaultProvider(id), models: new Map()};
        update(record.provider);
        records.set(id, record);
      },
      remove: id => records.delete(id),
      models: {
        set(id, models) { const r = records.get(id); if (!r) fail('Unknown provider'); r.models = recordModels(r.provider, models); },
        update(id, modelID, update) {
          const r = records.get(id); if (!r) fail('Unknown provider');
          const m = clone(r.models.get(modelID) ?? defaultModel(id, modelID));
          update(m); r.models.set(modelID, m);
        },
        remove: (id, modelID) => records.get(id)?.models.delete(modelID),
      },
    };
  }
  function integrationEditor() {
    const ensure = id => {
      if (!integrations.has(id)) integrations.set(id, {id, name: id});
      if (!methods.has(id)) methods.set(id, new Map());
      return methods.get(id);
    };
    const methodID = method => method.id ?? method.type;
    return {
      list: () => [...integrations.values()].map(clone),
      get: id => integrations.has(id) ? clone(integrations.get(id)) : undefined,
      update(id, update) { ensure(id); update(integrations.get(id)); },
      remove(id) { integrations.delete(id); methods.delete(id); },
      method: {
        list: id => [...(methods.get(id)?.values() ?? [])].map(item => clone(item.method)),
        update(item) { ensure(item.integrationID).set(methodID(item.method), item); },
        remove(id, method) { methods.get(id)?.delete(methodID(method)); },
      },
    };
  }
  function modelEditor() {
    return {
      list: id => [...candidates.entries()].filter(([providerID]) => !id || id === providerID).flatMap(([, models]) => [...models.values()].map(clone)),
      get: (id, modelID) => { const m = candidates.get(id)?.get(modelID); return m && clone(m); },
      update(id, modelID, update) {
        const models = candidates.get(id); if (!models) fail('Unavailable provider');
        const model = clone(models.get(modelID) ?? defaultModel(id, modelID));
        update(model); models.set(modelID, model);
      },
      remove: (id, modelID) => candidates.get(id)?.delete(modelID),
      default: {get: () => defaultSelection, set: (providerID, modelID) => { defaultSelection = {providerID, modelID}; }},
      provider: {list: providerEditor().list, get: providerEditor().get},
    };
  }
  function reload() {
    records = new Map(); integrations = new Map(); methods = new Map();
    replay(transforms.provider, providerEditor());
    for (const [id, {provider}] of records) {
      const integrationID = provider.integrationID ?? id;
      integrations.set(integrationID, {id: integrationID, name: provider.name ?? id});
      methods.set(integrationID, new Map([['key', {integrationID, method: {type: 'key', label: 'API key'}}]]));
    }
    replay(transforms.integration, integrationEditor());
    candidates = new Map([...records].filter(([, r]) => r.provider.activation !== 'disabled')
      .map(([id, r]) => [id, clone(r.models)]));
    defaultSelection = undefined;
    replay(transforms.model, modelEditor());
  }
  async function setup(auth, integrationID) {
    if (typeof cleanup === 'function') { const previous = cleanup; cleanup = undefined; await previous(); }
    activeAuth = auth; activeIntegration = integrationID;
    // Magpie starts discovery in the background. Its first connection-scoped
    // reload, not setup completion, publishes the authenticated catalog.
    let publish;
    catalogReady = auth && definition.id === '@magpie-community/opencode-qoder-auth' &&
      ['qoder-cn', 'qoder', 'qoder-team'].includes(integrationID)
      ? new Promise(resolve => { publish = resolve; }) : undefined;
    transforms = {provider: [], model: [], integration: []};
    hookList = [];
    reload();
    const domain = name => ({
      async transform(callback) { const handle = registration(transforms[name], callback); reload(); return {
        async dispose() { await handle.dispose(); reload(); },
      }; },
      async reload() {
        reload();
        if (records.get(integrationID)?.sourceConnection) publish?.();
      },
    });
    const output = data => ({location: {directory: process.cwd()}, data});
    const integrationInfo = id => ({
      ...integrationEditor().get(id), methods: integrationEditor().method.list(id),
      connections: id === activeIntegration && connection() ? [connection()] : [],
    });
    cleanup = await definition.setup({
      options: {}, location: {directory: process.cwd(), project: {id: 'lsm', directory: process.cwd(), canonical: process.cwd()}},
      app: {version: 'LSM'}, storage: durable,
      provider: {...domain('provider'), async list() { return output([...records.values()].map(r => clone(r.provider))); },
        async get({providerID}) { if (!records.has(providerID)) fail('Unknown provider'); return output(clone(records.get(providerID).provider)); }},
      model: {...domain('model'), async list() { return output(modelEditor().list().filter(m => m.enabled !== false)); },
        async default() { return output(defaultSelection && modelEditor().get(defaultSelection.providerID, defaultSelection.modelID)); }},
      integration: {...domain('integration'), async list() { return output([...integrations.keys()].map(integrationInfo)); },
        async get({integrationID: id}) { if (!integrations.has(id)) fail('Unknown integration'); return output(integrationInfo(id)); },
        connection: {
          async active(id) { return id === activeIntegration ? connection() : undefined; },
          async resolve(info) { return info?.id === connection()?.id && info?.id ? credential() : undefined; },
        }},
      aisdk: {async hook(name, callback, options) {
        if (name !== 'sdk' || typeof callback !== 'function') fail('Unsupported V2 AI SDK hook');
        return registration(hookList, {name, callback, providerID: options?.providerID});
      }},
      session: {async hook(name, callback, options) {
        if (!['model.request', 'http.request', 'http.response'].includes(name)) fail('Unsupported V2 session hook');
        return registration(hookList, {name, callback, providerID: options?.providerID});
      }},
    });
    reload();
  }
  await setup();
  function integrationFor(id) { return records.get(id)?.provider.integrationID ?? id; }
  function supportedMethods(id) {
    return [...(methods.get(integrationFor(id))?.values() ?? [])].filter(item => ['key', 'oauth'].includes(item.method.type));
  }
  function catalog(id) {
    const r = records.get(id);
    const provider = r?.provider ?? integrations.get(id) ?? {id, name: id};
    const models = Object.fromEntries([...(candidates.get(id) ?? [])].filter(([, m]) =>
      m.enabled !== false && (!m.type || m.type === 'chat')).map(([key, m]) => [key, {
      ...m, id: m.modelID ?? key,
      api: {id: m.modelID ?? key, npm: sdk(m.package ?? provider.package),
        url: modelBase(provider, m)},
    }]));
    return {name: provider.name, models};
  }
  function hooks(id) {
    return {
      version: 2,
      auth: {
        provider: id,
        methods: supportedMethods(id).map(item => {
          const method = item.method;
          const prompts = formPrompts(method.form);
          if (method.type === 'key') return {
            type: 'api', label: method.label ?? 'API key', prompts,
            async authorize(input) { const {key, ...metadata} = input; return {type: 'success', key, metadata}; },
          };
          return {
            type: 'oauth', label: method.label, prompts,
            async authorize(answers) {
              const auth = await item.authorize(answers ?? {});
              if (!['auto', 'code'].includes(auth.mode)) fail('Invalid OAuth mode');
              if (auth.mode === 'auto') Promise.resolve(auth.callback).catch(() => {});
              return {
                url: auth.url, instructions: auth.instructions, method: auth.mode,
                async callback(code) {
                  const result = await (auth.mode === 'auto' ? auth.callback : auth.callback(code));
                  if (result.type !== 'oauth' || result.methodID !== method.id) fail('Invalid OAuth result');
                  return {...result, type: 'success', methodID: method.id, integrationID: item.integrationID};
                },
              };
            },
          };
        }),
        async refresh(auth) {
          const method = supportedMethods(id).find(item => item.method.id === auth.methodID);
          return method?.refresh ? await method.refresh({...auth, type: 'oauth'}) : undefined;
        },
        async loader(getAuth, _provider, params) {
          const auth = await getAuth();
          const integrationID = auth.integrationID ?? integrationFor(id);
          await setup(auth, integrationID);
          const source = records.get(id);
          const model = candidates.get(id)?.get(params?.model ?? params?.wireModel) ??
            [...(candidates.get(id)?.values() ?? [])].find(m => m.modelID === params?.wireModel);
          const baseURL = source && modelBase(source.provider, model);
          const run = async (name, event) => {
            for (const hook of hookList)
              if (hook.name === name && (!hook.providerID || hook.providerID === id)) await hook.callback(event);
          };
          const options = {...source?.provider.settings, ...model?.settings, baseURL,
            apiKey: auth.type === 'api' ? auth.key : auth.access,
            headers: {...source?.provider.headers, ...model?.headers},
            fetch: globalThis.fetch};
          await run('sdk', {providerID: id, options});
          if (options.baseURL !== baseURL) fail('SDK base URL changed');
          return {
            apiKey: options.apiKey, baseURL, headers: options.headers,
            body: {...source?.provider.body, ...model?.body},
            async fetch(url, init) {
              const context = {sessionID: params.sessionID ?? '', agent: 'lsm',
                model: {providerID: id, id: model?.id ?? params.model ?? params.wireModel}, kind: 'primary'};
              const event = {...context, baseURL, headers: Object.fromEntries(new Headers(init.headers))};
              await run('model.request', event);
              // Endpoint changes must be explicitly discovered and saved; do not
              // forward credentials to a different base as a side effect.
              if (event.baseURL !== baseURL) fail('Request base URL changed');
              const requestEvent = {...context, request: new Request(url, {...init, headers: event.headers})};
              await run('http.request', requestEvent);
              if (new URL(requestEvent.request.url).origin !== new URL(url).origin) fail('Request origin changed');
              const response = await options.fetch(requestEvent.request, {redirect: 'error'});
              const responseEvent = {...context, request: requestEvent.request, response};
              await run('http.response', responseEvent);
              return responseEvent.response;
            },
          };
        },
      },
      provider: {async models() {
        // The host RPC deadline bounds discovery. Never delay ordinary chat.
        if (catalogReady && !records.get(id)?.sourceConnection) await catalogReady;
        const models = catalog(id).models;
        // On gateway failure the bridge republishes the bundled CN tiers.
        // Fail discovery rather than overwrite a previously usable channel.
        const tiers = ['ultimate', 'performance', 'efficient', 'lite'];
        if (catalogReady && id === 'qoder-cn' && Object.keys(models).length === tiers.length &&
            tiers.every(key => Object.hasOwn(models, key))) fail('Account catalog unavailable');
        return models;
      }},
    };
  }
  return {
    ids() {
      const ids = new Set([...records.keys(), ...integrations.keys()].filter(id =>
        records.has(id) || ![...records.values()].some(r => r.provider.integrationID === id)));
      return [...ids].filter(id => supportedMethods(id).length);
    },
    catalog, hooks, async close() { if (typeof cleanup === 'function') await cleanup(); },
  };
}
