// Uses the public V2 definition shape; also usable with Plugin.define from the SDK.
export function makePlugin(baseURL = 'https://v2.example.invalid/v1') {
  return {
    id: 'lsm-v2-fixture',
    async setup(ctx) {
      const visits = await ctx.storage.get('visits') ?? 0;
      await ctx.storage.set('visits', visits + 1);
      const connection = await ctx.integration.connection.active('fixture-login');
      const credential = connection ? await ctx.integration.connection.resolve(connection) : undefined;
      await ctx.provider.transform(editor => {
        editor.add({
          info: {id: 'v2', name: 'V2 fixture', integrationID: 'fixture-login', activation: 'enabled',
            package: 'aisdk:@ai-sdk/openai-compatible@2.0.41', settings: {baseURL},
            headers: {'x-fixture-provider': 'provider'}, body: {fixture: 'provider'}},
          models: [
            {id: 'alias', modelID: 'wire-v2', providerID: 'v2', name: 'Source', enabled: true,
              limit: {context: 100000, output: 8000}},
            {id: 'disabled', providerID: 'v2', name: 'Disabled', enabled: false},
            {id: 'deprecated', providerID: 'v2', name: 'Deprecated', status: 'deprecated'},
          ],
        });
        if (credential) {
          editor.models.update('v2', 'alias', model => { model.limit.context = 150000; });
          editor.models.update('v2', 'account', model => { model.limit = {context: 40000, output: 4000}; });
        }
      });
      await ctx.model.transform(editor => {
        const source = editor.provider.get('v2').models.get('alias');
        editor.update('v2', 'alias', model => {
          model.name = 'Transformed';
          model.limit.context = source.limit.context - 1000;
          model.headers = {'x-fixture-model': 'model'};
          model.body = {fixture: 'model'};
        });
        editor.remove('v2', 'deprecated');
      });
      await ctx.integration.transform(editor => {
        editor.update('fixture-login', integration => { integration.name = 'Fixture Login'; });
        editor.method.update({integrationID: 'fixture-login', method: {type: 'oauth', id: 'browser', label: 'Browser',
          form: [
            {key: 'region', type: 'string', title: 'Region', default: 'global', required: true,
              options: [{value: 'global', label: 'Global'}, {value: 'local', label: 'Local'}]},
            {key: 'count', type: 'integer', title: 'Count', required: true, minimum: 1, maximum: 10,
              when: [{key: 'region', op: 'eq', value: 'global'}]},
            {key: 'hidden', type: 'string', hidden: true, default: 'configured'},
            {key: 'features', type: 'multiselect', title: 'Features', options: [
              {label: 'A', value: 'a'}, {label: 'B', value: 'b'}], minItems: 1, maxItems: 2},
            {key: 'enabled', type: 'boolean', title: 'Enabled', default: true,
              when: [{key: 'features', op: 'eq', value: 'a'}]},
          ]},
          async authorize(answer) {
            if (answer.region !== 'global' || answer.count !== 3 || answer.hidden !== 'configured' || answer.features.join(',') !== 'a,b' || answer.enabled !== true) throw Error('invalid form');
            return {mode: 'code', url: 'https://login.example.invalid/authorize', instructions: 'Fixture code',
              async callback(code) {
                if (code !== 'fixture-v2') throw Error('invalid code');
                return {type: 'oauth', methodID: 'browser', access: 'expired-v2', refresh: 'refresh-v2', expires: Date.now() - 1};
              }};
          },
          async refresh(auth) {
            return {...auth, access: 'renewed-v2', refresh: 'rotated-v2', expires: Date.now() + 3600000};
          },
        });
        editor.method.update({integrationID: 'fixture-login', method: {type: 'oauth', id: 'device', label: 'Device'},
          async authorize() {
            return {mode: 'auto', url: 'https://login.example.invalid/device', instructions: 'Fixture device',
              callback: Promise.resolve({type: 'oauth', methodID: 'device', access: 'device-v2', refresh: 'refresh-v2', expires: Date.now() + 3600000})};
          },
        });
      });
      const providerInfo = (await ctx.provider.get({providerID: 'v2'})).data;
      const models = (await ctx.model.list()).data;
      const integration = (await ctx.integration.get({integrationID: 'fixture-login'})).data;
      if (providerInfo.id !== 'v2' || !models.some(m => m.id === 'alias') ||
          !integration.methods.some(m => m.id === 'browser')) throw Error('invalid API response');
      const unexpected = () => { throw Error('unexpected SDK hook'); };
      await ctx.aisdk.hook('sdk', unexpected, {providerID: 'other'});
      await (await ctx.aisdk.hook('sdk', unexpected)).dispose();
      await ctx.aisdk.hook('sdk', ({options}) => {
        options.headers['x-sdk-option'] = 'yes';
        const next = options.fetch;
        options.fetch = (request, init) => {
          request.headers.set('x-sdk-fetch', 'wrapped');
          return next(request, init);
        };
      }, {providerID: 'v2'});
      await ctx.session.hook('model.request', event => {
        event.headers['x-fixture-session'] = event.sessionID;
        event.headers['x-fixture-credential'] = credential?.type ?? 'none';
      }, {providerID: 'v2'});
      await ctx.session.hook('http.request', event => {
        event.request.headers.set('x-fixture-http', 'request');
      }, {providerID: 'v2'});
      await ctx.session.hook('http.response', event => {
        event.response = new Response(event.response.body, {
          status: event.response.status, headers: {...Object.fromEntries(event.response.headers), 'x-fixture-response': 'yes'},
        });
      }, {providerID: 'v2'});
      return async () => { await ctx.storage.set('cleanup', true); };
    },
  };
}

// A dual-version package must select V2 without invoking its legacy entry.
export default {...makePlugin(), server() { throw Error('V1 fallback must not be invoked'); }};
