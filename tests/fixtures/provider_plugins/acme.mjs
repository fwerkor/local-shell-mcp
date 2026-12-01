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
        async fetch(url, init) {
          const body = JSON.parse(init.body);
          if (init.headers.get('authorization') !== 'Bearer ' + auth.key ||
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
    async usage() { return {used: 3, total: 100}; },
    methods: [
    { type: 'api', label: 'API key', prompts: [
      { type: 'select', key: 'region', message: 'Region', options: [{label: 'Global', value: 'global'}, {label: 'Local', value: 'local'}] },
      { type: 'text', key: 'team', message: 'Team', when: { key: 'region', op: 'eq', value: 'global' }, validate: value => value.startsWith('t-') ? undefined : 'invalid' },
      { type: 'password', key: 'secret', message: 'Secret', condition: answers => answers.team === 't-demo' },
    ] },
    { type: 'oauth', label: 'Browser' },
  ] },
});
