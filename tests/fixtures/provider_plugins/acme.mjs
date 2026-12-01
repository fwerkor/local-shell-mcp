export default async () => ({
  config: async config => {
    config.provider.acme = {
      name: 'Acme test provider', npm: '@ai-sdk/openai-compatible', api: 'https://api.acme.example/v1',
      models: { coder: { name: 'Coder', limit: { context: 200000, output: 32000 } }, old: { status: 'deprecated' } },
    };
  },
  auth: { provider: 'acme', methods: [
    { type: 'api', label: 'API key', prompts: [
      { type: 'select', key: 'region', message: 'Region', options: [{label: 'Global', value: 'global'}, {label: 'Local', value: 'local'}] },
      { type: 'text', key: 'team', message: 'Team', when: { key: 'region', op: 'eq', value: 'global' }, validate: value => value.startsWith('t-') ? undefined : 'invalid' },
      { type: 'password', key: 'secret', message: 'Secret', condition: answers => answers.team === 't-demo' },
    ] },
    { type: 'oauth', label: 'Browser' },
  ] },
});
