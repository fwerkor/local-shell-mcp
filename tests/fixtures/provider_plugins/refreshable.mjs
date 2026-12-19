import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

function catalogModels() {
  return JSON.parse(readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'models.json'), 'utf8'));
}

export default async () => ({
  config: async config => {
    config.provider.acme = {
      name: 'Acme test provider', npm: '@ai-sdk/openai-compatible', api: 'https://api.acme.example/v1',
      models: catalogModels(),
    };
  },
  auth: { provider: 'acme',
    async loader(getAuth) {
      const auth = await getAuth();
      return {
        baseURL: 'https://api.acme.example/v1',
        apiKey: auth.key ?? auth.access,
      };
    },
    methods: [
      { type: 'api', label: 'API key' },
    ] },
});
