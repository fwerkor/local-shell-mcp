import {
  favoriteEntryKey,
  hasStaleFavoriteKeys,
  orderPinnedFavorites,
  pruneStaleFavoriteKeys,
} from './pinnedFavoritesOrder';

describe('model selector pinned order', () => {
  const first = { endpoint: 'Codex', model: 'gpt' };
  const second = { endpoint: 'DeepSeek', model: 'flash' };
  const agent = { agentId: 'agent_1' };
  const spec = { spec: 'configured' };

  it('uses saved order across models, agents and specs without including chats', () => {
    expect(
      orderPinnedFavorites(
        [first, second, agent, spec],
        [
          'convo:one',
          favoriteEntryKey(agent),
          favoriteEntryKey(second),
          'convo:two',
          favoriteEntryKey(first),
        ],
      ),
    ).toEqual([agent, second, first, spec]);
  });

  it('deduplicates membership and saved keys, ignores stale pins, and appends new pins', () => {
    expect(
      orderPinnedFavorites(
        [first, first, agent, second],
        ['agent:removed', favoriteEntryKey(second), favoriteEntryKey(second)],
      ),
    ).toEqual([second, first, agent]);
  });

  it('keeps identically named models from distinct channels separate', () => {
    const other = { ...first, endpoint: 'Other' };
    expect(orderPinnedFavorites([first, other], [favoriteEntryKey(other)])).toEqual([other, first]);
    expect(favoriteEntryKey({ endpoint: 'a:b', model: 'c' })).not.toBe(
      favoriteEntryKey({ endpoint: 'a', model: 'b:c' }),
    );
  });
});

describe('pruning stale pinned-order keys', () => {
  const first = { endpoint: 'Codex', model: 'gpt' };
  const second = { endpoint: 'DeepSeek', model: 'flash' };
  const agent = { agentId: 'agent_1' };
  const spec = { spec: 'configured' };
  const favorites = [first, second, agent, spec];

  it('drops keys whose favorite was removed, keeping the rest in place', () => {
    const stored = [
      favoriteEntryKey(first),
      favoriteEntryKey({ endpoint: 'Renamed', model: 'gone' }),
      favoriteEntryKey(second),
    ];
    expect(pruneStaleFavoriteKeys(favorites, stored)).toEqual([
      favoriteEntryKey(first),
      favoriteEntryKey(second),
    ]);
  });

  it('never prunes pinned conversations, which share the stored order', () => {
    const stored = ['convo:one', 'agent:removed', 'convo:two'];
    expect(pruneStaleFavoriteKeys(favorites, stored)).toEqual(['convo:one', 'convo:two']);
  });

  it('prunes stale agent and spec keys left by the deleted-entry cleanup', () => {
    const stored = [
      'agent:removed',
      'spec:removed',
      favoriteEntryKey(agent),
      favoriteEntryKey(spec),
    ];
    expect(pruneStaleFavoriteKeys(favorites, stored)).toEqual([
      favoriteEntryKey(agent),
      favoriteEntryKey(spec),
    ]);
  });

  it('leaves a clean order untouched and reports no stale keys', () => {
    const stored = ['convo:one', favoriteEntryKey(first), favoriteEntryKey(agent)];
    expect(pruneStaleFavoriteKeys(favorites, stored)).toEqual(stored);
    expect(hasStaleFavoriteKeys(favorites, stored)).toBe(false);
  });

  it('reports stale keys only for model/agent/spec keys, not conversations', () => {
    expect(hasStaleFavoriteKeys(favorites, ['convo:one', 'convo:two'])).toBe(false);
    expect(hasStaleFavoriteKeys(favorites, ['convo:one', 'agent:removed'])).toBe(true);
    expect(hasStaleFavoriteKeys(favorites, [favoriteEntryKey(first), 'spec:removed'])).toBe(true);
  });

  it('keeps keys whose favorite exists even when the view cannot resolve it yet', () => {
    /* A favorite whose endpoint has not loaded still has a key in the
     * membership, so pruning must not drop it as if it were gone. */
    const stored = [favoriteEntryKey(second)];
    expect(pruneStaleFavoriteKeys(favorites, stored)).toEqual(stored);
    expect(hasStaleFavoriteKeys(favorites, stored)).toBe(false);
  });
});
