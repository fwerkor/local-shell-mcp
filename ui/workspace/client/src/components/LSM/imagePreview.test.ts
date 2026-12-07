import { previewPixels } from './imagePreview';

describe('image previews', () => {
  test('decodes a frame whose byte length matches its size', () => {
    const pixels = previewPixels(btoa('rgba'), 1, 1);
    expect(pixels).toEqual(Uint8ClampedArray.from([114, 103, 98, 97]));
  });

  test('ignores a truncated or undecodable payload instead of throwing', () => {
    expect(previewPixels(btoa('no'), 1, 1)).toBeNull();
    expect(previewPixels('@@@', 1, 1)).toBeNull();
    expect(previewPixels(btoa('rgba'), 0, 1)).toBeNull();
    expect(previewPixels('', 1, 1)).toBeNull();
    expect(previewPixels(undefined, 1, 1)).toBeNull();
    expect(previewPixels(btoa('rgba'), undefined, 1)).toBeNull();
    expect(previewPixels(btoa('rgba'), 1.5, 1)).toBeNull();
  });
});
