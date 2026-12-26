import type { Favorite } from '~/store/favorites';

/** Length-prefix the endpoint to avoid collisions between arbitrary endpoint and model IDs. */
export const favoriteEntryKey = (favorite: Favorite): string => {
  if (favorite.agentId) {
    return `agent:${favorite.agentId}`;
  }
  if (favorite.spec) {
    return `spec:${favorite.spec}`;
  }
  const endpoint = favorite.endpoint ?? '';
  return `model:${endpoint.length}:${endpoint}:${favorite.model ?? ''}`;
};

/** Existing keys first, new favorites in membership order. Ignore conversation pins. */
export function orderPinnedFavorites(
  favorites: Favorite[],
  storedOrder: string[] = [],
): Favorite[] {
  const byKey = new Map(favorites.map((favorite) => [favoriteEntryKey(favorite), favorite]));
  return [...new Set([...storedOrder, ...byKey.keys()])].flatMap((key) => {
    const favorite = byKey.get(key);
    return favorite ? [favorite] : [];
  });
}

/** Drop stored-order keys whose favorite no longer exists.
 *
 *  A favorite can disappear without the stored order being told: removing it
 *  only writes the favorites list, the cleanup that prunes deleted agents and
 *  specs does the same, and a renamed channel leaves a model favorite whose
 *  endpoint no longer resolves. The stored order is shared with pinned
 *  conversations, so those keys are passed through untouched and only the
 *  model/agent/spec keys are pruned. Keys that still have a favorite keep
 *  their position, including ones this view cannot currently resolve. */
export function pruneStaleFavoriteKeys(favorites: Favorite[], storedOrder: string[]): string[] {
  const members = new Set(favorites.map(favoriteEntryKey));
  return storedOrder.filter((key) => key.startsWith('convo:') || members.has(key));
}

/** Whether pruning would change anything, so callers can skip a no-op write. */
export function hasStaleFavoriteKeys(favorites: Favorite[], storedOrder: string[]): boolean {
  const members = new Set(favorites.map(favoriteEntryKey));
  return storedOrder.some((key) => !key.startsWith('convo:') && !members.has(key));
}
