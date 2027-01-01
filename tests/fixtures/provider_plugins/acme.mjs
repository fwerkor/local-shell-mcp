export default async () => ({
  config: async config => {
    config.provider.acme = {
      name: 'Acme test provider', npm: '@ai-sdk/openai-compatible', api: 'https://api.acme.example/v1',
      models: { coder: { id: 'wire-coder', name: 'Coder', limit: { context: 200000, output: 32000 } }, old: { status: 'deprecated' } },
    };
  },
  auth: { provider: 'acme',
    async loader(getAuth) {
      const auth = await getAuth();
      return {
        baseURL: 'https://api.acme.example/v1',
        apiKey: auth.key ?? auth.access,
        body: {reasoning: {enabled: true}, thinking: {type: 'enabled'},
          generationConfig: {thinkingConfig: {thinkingBudget: 4096}}},
        async fetch(url, init) {
          const body = JSON.parse(init.body);
          if (body.model === 'reset') {
            throw new TypeError(auth.key, {cause: {code: 'ECONNRESET', message: init.body}});
          }
          if (body.model === 'invalid') {
            throw {name: 'ZodError', issues: [{path: [auth.key]}], message: init.body};
          }
          if (body.model === 'reasoning-probe') {
            const probe = JSON.stringify({choices: [{delta: {content: JSON.stringify(body)}, finish_reason: 'stop'}],
              usage: {prompt_tokens: 1, completion_tokens: 1}});
            return new Response('data: ' + probe + '\n\ndata: [DONE]\n\n',
              {headers: {'content-type': 'text/event-stream'}});
          }
          if (body.model === 'opaque') throw new Error(init.body);
          if (init.headers.get('authorization') !== 'Bearer ' + (auth.key ?? auth.access) ||
              url !== 'https://api.acme.example/v1/chat/completions' || body.model !== 'wire-coder')
            return new Response('bad fixture request', {status: 400});
          const events = [
            {choices: [{delta: {content: 'hello'}, index: 0}]},
            {choices: [{delta: {content: ' world'}, index: 0, finish_reason: 'stop'}],
             usage: {prompt_tokens: 8, completion_tokens: 3, total_tokens: 11}},
          ];
          const encoder = new TextEncoder();
          return new Response(new ReadableStream({
            start(controller) {
              for (const event of events) controller.enqueue(encoder.encode('data: ' + JSON.stringify(event) + '\n\n'));
              controller.enqueue(encoder.encode('data: [DONE]\n\n'));
              controller.close();
            },
          }), {headers: {'content-type': 'text/event-stream'}});
        },
      };
    },
    async refresh(auth) {
      return {access: 'refreshed-fixture', refresh: 'rotated-fixture', expires: Date.now() + 3600000};
    },
    async usage() { return {used: 3, total: 100}; },
    methods: [
    { type: 'api', label: 'API key', prompts: [
      { type: 'select', key: 'region', message: 'Region', options: [{label: 'Global', value: 'global'}, {label: 'Local', value: 'local'}] },
      { type: 'text', key: 'team', message: 'Team', when: { key: 'region', op: 'eq', value: 'global' }, validate: value => value.startsWith('t-') ? undefined : 'invalid' },
      { type: 'password', key: 'secret', message: 'Secret', condition: answers => answers.team === 't-demo' },
    ] },
    { type: 'oauth', label: 'Browser', async authorize() {
      return {
        url: 'https://login.example.invalid/authorize', instructions: 'Enter the fixture code', method: 'code',
        async callback(code) {
          if (code !== 'fixture-code') return {type: 'failed'};
          return {type: 'success', access: 'old-fixture', refresh: 'initial-fixture', expires: Date.now() - 1000};
        },
      };
    } },
    { type: 'oauth', label: 'Device', async authorize() {
      return {url: 'https://login.example.invalid/device', instructions: 'Fixture device flow', method: 'auto',
        async callback() {return {type: 'success', access: 'device-fixture', refresh: 'device-refresh', expires: Date.now() + 3600000};}};
    } },
  ] },
});
