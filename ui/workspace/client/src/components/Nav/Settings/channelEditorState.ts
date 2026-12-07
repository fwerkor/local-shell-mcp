import { createContext, useContext, useLayoutEffect } from 'react';

// Settings search replaces the rendered section. Keep it inactive while a
// channel editor owns a draft or an in-progress authorization.
export const ChannelEditorActivityContext = createContext<(active: boolean) => void>(() => {});

export function useChannelEditorActivity(active: boolean) {
  const setActive = useContext(ChannelEditorActivityContext);
  useLayoutEffect(() => {
    if (!active) return;
    setActive(true);
    return () => setActive(false);
  }, [active, setActive]);
}
