import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useToastContext } from '@librechat/client';
import { NotificationSeverity } from '~/common';
import useLocalize from '~/hooks/useLocalize';

type Action = { label: string; run: () => void };
type Menu = {
  x: number;
  y: number;
  actions: Action[];
  previousFocus: HTMLElement | null;
  host: Element;
};

// Editors and terminal emulators own their editing and clipboard semantics.
const nativeSelector =
  'input, textarea, select, [contenteditable]:not([contenteditable="false"]), .monaco-editor, .xterm, [data-native-context-menu]';

function webUrl(value: string) {
  try {
    const url = new URL(value, window.location.href);
    return ['http:', 'https:'].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

export default function GlobalContextMenu() {
  const localize = useLocalize();
  const { showToast } = useToastContext();
  const [menu, setMenu] = useState<Menu | null>(null);
  const surface = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const copy = (value: string) => {
      void (async () => {
        try {
          await navigator.clipboard.writeText(value);
          showToast({ message: localize('com_ui_copied_to_clipboard') });
        } catch {
          showToast({
            message: localize('com_ui_copy_failed'),
            severity: NotificationSeverity.ERROR,
          });
        }
      })();
    };

    const closePrevious = (event: MouseEvent) => {
      if (!(event.target instanceof Node) || !surface.current?.contains(event.target))
        setMenu(null);
    };
    const handle = (event: MouseEvent) => {
      // Bubble after React and editor handlers so dedicated menus take precedence.
      if (event.defaultPrevented || !(event.target instanceof Element)) return;
      const target = event.target;
      if (target.closest(nativeSelector) || surface.current?.contains(target)) return;
      event.preventDefault();

      const actions: Action[] = [];
      const addCopy = (label: string, value: string) =>
        actions.push({ label, run: () => copy(value) });
      const addOpen = (label: string, url: string) =>
        actions.push({
          label,
          run: () => {
            window.open(url, '_blank', 'noopener,noreferrer');
          },
        });
      const selection = window.getSelection()?.toString();
      if (selection) addCopy(localize('com_lsm_context_copy_selection'), selection);

      const link = target.closest<HTMLAnchorElement>('a[href]');
      const href = link && webUrl(link.href);
      if (href) {
        addOpen(localize('com_lsm_context_open_link'), href);
        addCopy(localize('com_ui_copy_link'), href);
      }
      const image = target.closest<HTMLImageElement>('img');
      // A bearer-protected preview renders from a short-lived object URL. Copy
      // the durable attachment address instead, or the copied link would only
      // resolve inside this page.
      const source = image?.dataset.sourceUrl;
      const src = image && webUrl(source || image.currentSrc || image.src);
      if (src) {
        addOpen(localize('com_lsm_context_open_image'), src);
        addCopy(localize('com_lsm_context_copy_image'), src);
      }

      // Explicitly opted-in toolbar actions retain their existing handlers and guards.
      const row = target.closest('[data-context-scope]');
      row?.querySelectorAll<HTMLButtonElement>('button[data-context-action]').forEach((button) => {
        if (button.closest('[data-context-scope]') !== row) return;
        const label = button.getAttribute('aria-label');
        if (label && !button.disabled && button.getAttribute('aria-disabled') !== 'true') {
          actions.push({
            label,
            run: () => {
              if (
                button.isConnected &&
                !button.disabled &&
                button.getAttribute('aria-disabled') !== 'true'
              ) {
                button.click();
              }
            },
          });
        }
      });
      addCopy(localize('com_lsm_context_copy_page'), window.location.href);

      const rect = target.getBoundingClientRect();
      const keyboard = event.clientX === 0 && event.clientY === 0 && event.button !== 2;
      setMenu({
        x: keyboard ? rect.left : event.clientX,
        y: keyboard ? rect.bottom : event.clientY,
        actions,
        host: target.closest('[role="dialog"], [role="alertdialog"], dialog') ?? document.body,
        previousFocus:
          document.activeElement instanceof HTMLElement ? document.activeElement : null,
      });
    };
    document.addEventListener('contextmenu', closePrevious, true);
    document.addEventListener('contextmenu', handle);
    return () => {
      document.removeEventListener('contextmenu', closePrevious, true);
      document.removeEventListener('contextmenu', handle);
    };
  }, [localize, showToast]);

  useLayoutEffect(() => {
    if (!menu || !surface.current) return;
    const el = surface.current;
    el.style.left = '0px';
    el.style.top = '0px';
    const rect = el.getBoundingClientRect();
    el.style.left =
      Math.max(4, Math.min(menu.x, window.innerWidth - rect.width - 4)) - rect.left + 'px';
    el.style.top =
      Math.max(4, Math.min(menu.y, window.innerHeight - rect.height - 4)) - rect.top + 'px';
    el.querySelector('button')?.focus({ preventScroll: true });
  }, [menu]);

  useEffect(() => {
    if (!menu) return;
    const dismiss = (event: PointerEvent) => {
      if (!surface.current?.contains(event.target as Node)) setMenu(null);
    };
    const close = () => setMenu(null);
    document.addEventListener('pointerdown', dismiss, true);
    window.addEventListener('resize', close);
    window.addEventListener('blur', close);
    const scroll = (event: Event) => {
      if (!(event.target instanceof Node) || !surface.current?.contains(event.target)) close();
    };
    window.addEventListener('scroll', scroll, true);
    window.addEventListener('popstate', close);
    return () => {
      document.removeEventListener('pointerdown', dismiss, true);
      window.removeEventListener('resize', close);
      window.removeEventListener('blur', close);
      window.removeEventListener('scroll', scroll, true);
      window.removeEventListener('popstate', close);
    };
  }, [menu]);

  if (!menu) return null;
  return createPortal(
    <div
      ref={surface}
      role="menu"
      aria-label={localize('com_ui_more_options')}
      className="fixed z-[999] max-h-[calc(100dvh-8px)] w-max min-w-40 max-w-[calc(100vw-8px)] overflow-auto rounded-lg border border-border-medium bg-surface-primary p-1 text-sm text-text-primary shadow-lg"
      onContextMenu={(event) => {
        event.preventDefault();
        event.stopPropagation();
      }}
      onKeyDown={(event) => {
        if (event.key === 'Escape' || event.key === 'Tab') {
          event.stopPropagation();
          setMenu(null);
          menu.previousFocus?.focus({ preventScroll: true });
          if (event.key === 'Escape') event.preventDefault();
          return;
        }
        const buttons = Array.from(surface.current?.querySelectorAll('button') ?? []);
        const current = buttons.indexOf(document.activeElement as HTMLButtonElement);
        let next = -1;
        if (event.key === 'ArrowDown') next = (current + 1) % buttons.length;
        else if (event.key === 'ArrowUp') next = (current - 1 + buttons.length) % buttons.length;
        else if (event.key === 'Home') next = 0;
        else if (event.key === 'End') next = buttons.length - 1;
        if (next >= 0) {
          event.preventDefault();
          buttons[next]?.focus();
        }
      }}
    >
      {menu.actions.map((action, index) => (
        <button
          key={index}
          type="button"
          role="menuitem"
          tabIndex={-1}
          className="block w-full rounded px-3 py-1.5 text-left hover:bg-surface-hover focus:bg-surface-hover focus:outline-none"
          onClick={() => {
            setMenu(null);
            menu.previousFocus?.focus({ preventScroll: true });
            action.run();
          }}
        >
          {action.label}
        </button>
      ))}
    </div>,
    menu.host,
  );
}
