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

function modelCatalog(id) {
  const provider = config.provider[id] ?? {};
  const models = Object.entries(provider.models ?? {}).map(([key, model]) => ({
    id: key, apiId: text(model.api?.id, text(model.id, key)), name: text(model.name, key),
    npm: text(model.api?.npm, text(model.provider?.npm, text(provider.npm))),
    api: text(model.api?.url, text(model.provider?.api, text(provider.api))),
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
  return [...providers.keys()].map(modelCatalog);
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

async function nextPrompt(params) {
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
  return { complete: true };
}

const handlers = { init, providers: () => [...providers.keys()].map(modelCatalog), prompt: nextPrompt, validate: nextPrompt };
for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  let id = null;
  try {
    const request = JSON.parse(line);
    id = request.id ?? null;
    if (!Object.hasOwn(handlers, request.method)) fail();
    const result = await handlers[request.method](request.params ?? {});
    send(JSON.stringify({ id, result }) + '\n');
  } catch {
    send(JSON.stringify({ id, error: { message: 'Provider plugin metadata operation failed' } }) + '\n');
  }
}
