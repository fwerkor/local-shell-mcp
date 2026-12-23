export default {
  id: '@magpie-community/opencode-qoder-auth',
  async setup(ctx) {
    const id = 'qoder-cn';
    const info = {id, package: 'aisdk:@ai-sdk/openai-compatible@2.0.41',
      settings: {baseURL: 'https://example.invalid'}};
    let models = ['ultimate', 'performance', 'efficient', 'lite'].map(id => ({id}));
    let sourceConnection;
    await ctx.provider.transform(editor => editor.add({info, models, sourceConnection}));
    const connection = await ctx.integration.connection.active(id);
    if (!connection) return;
    const auth = await ctx.integration.connection.resolve(connection);
    const timer = setTimeout(async () => {
      if (auth.access !== 'fallback') models = [{id: 'qmodel_latest'}, {id: 'dmodel'}];
      sourceConnection = connection;
      await ctx.provider.reload();
    }, 40);
    return () => clearTimeout(timer);
  },
};
