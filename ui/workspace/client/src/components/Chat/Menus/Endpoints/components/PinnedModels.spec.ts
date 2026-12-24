/**
 * Guards the pointer path of the pinned-row reorder.
 *
 * Pressing a row focuses it, and the menu item's own `onFocus` then moves focus
 * silently back to the search combobox. Moving focus during the press cancels
 * the browser's native drag start, so `dragstart` never fires and a pointer drag
 * does nothing at all -- no drag image, no reorder, no error. The row therefore
 * holds that focus transfer back for as long as the press lasts.
 *
 * These assertions describe the mechanism rather than re-deriving it, so a
 * refactor that drops the hold fails here instead of only in a browser.
 */
import { readFileSync } from 'fs';
import { join } from 'path';

const source = readFileSync(join(__dirname, 'PinnedModels.tsx'), 'utf-8');

describe('pinned model row pointer drag', () => {
  it('holds back the menu item focus transfer while a press is in flight', () => {
    expect(source).toMatch(/const pressedRef = useRef\(false\)/);
    expect(source).toMatch(/if \(pressedRef\.current\) \{\s*event\.stopPropagation\(\);/);
  });

  it('stops the focus event in the capture phase, before React delivers it', () => {
    /* React listens for `focusin` at its root, so a row-level capture listener
     * is the only place the transfer can still be stopped. */
    expect(source).toMatch(/addEventListener\('focus', holdFocus, true\)/);
    expect(source).toMatch(/addEventListener\('focusin', holdFocus, true\)/);
  });

  it('only starts holding on a primary-button press', () => {
    expect(source).toMatch(/if \(event\.button === 0\) \{\s*pressedRef\.current = true;/);
  });

  it('releases the hold on every way a press can end', () => {
    /* Left held, the next keyboard press on the row would never reach the
     * menu's own focus handling. */
    expect(source).toMatch(/window\.addEventListener\('mouseup', release, true\)/);
    expect(source).toMatch(/window\.addEventListener\('blur', release\)/);
    expect(source).toMatch(/row\.addEventListener\('dragend', release, true\)/);
  });

  it('detaches every listener it added', () => {
    for (const [, target, handler] of source.matchAll(
      /(\w+)\.addEventListener\('(\w+)', (\w+), true\)/g,
    )) {
      expect(source).toContain(`${target}.removeEventListener('`);
    }
    expect(source).toMatch(/row\.removeEventListener\('mousedown', onMouseDown, true\)/);
    expect(source).toMatch(/row\.removeEventListener\('focus', holdFocus, true\)/);
    expect(source).toMatch(/row\.removeEventListener\('focusin', holdFocus, true\)/);
    expect(source).toMatch(/window\.removeEventListener\('mouseup', release, true\)/);
    expect(source).toMatch(/window\.removeEventListener\('blur', release\)/);
    expect(source).toMatch(/row\.removeEventListener\('dragend', release, true\)/);
  });

  it('leaves rows that cannot be dragged on the menu default behaviour', () => {
    expect(source).toMatch(/if \(!row \|\| !enabled \|\| !hasHoverPointer\) \{\s*return;/);
  });
});
