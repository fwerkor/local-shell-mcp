// A V1 authentication-only plugin relies on the host provider source.
export default async () => ({
  auth: {
    provider: 'openai',
    methods: [{
      type: 'oauth', label: 'Fixture sign-in',
      async authorize() {
        return {url: 'https://example.invalid/authorize', method: 'code',
          async callback() { return {type: 'success', access: 'fixture-access',
            refresh: 'fixture-refresh', expires: Date.now() + 60000}; }};
      },
    }],
    async loader(getAuth, provider) {
      if (!provider.models?.coder) throw Error('missing host catalog');
      return {baseURL: 'https://account.example.invalid/v1', apiKey: (await getAuth()).access};
    },
  },
});
