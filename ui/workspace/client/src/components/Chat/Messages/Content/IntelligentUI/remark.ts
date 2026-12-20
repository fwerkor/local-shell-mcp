import type { Root } from 'mdast';

// Transform only assistant top-level fences. A closing fence is mandatory before
// activating JavaScript, including when generation was cancelled or truncated.
export function remarkIntelligentUI(baseIndex = 0) {
  return (tree: Root, file: { value: unknown }) => {
    const markdown = String(file.value);
    tree.children.forEach((node, index) => {
      if (node.type !== 'code' || node.lang !== 'lsmui' || !node.position) return;
      const raw = markdown.slice(node.position.start.offset, node.position.end.offset);
      const fence = /^(`{3,}|~{3,})/.exec(raw)?.[1];
      if (!fence) return;
      const last = raw.slice(raw.lastIndexOf('\n') + 1).trim();
      const closed = last.startsWith(fence) && [...last].every((c) => c === fence[0]);
      tree.children[index] = {
        type: 'paragraph',
        children: [],
        data: {
          hName: 'lsm-widget',
          hProperties: {
            source: node.value,
            title: node.meta?.trim().slice(0, 120) ?? '',
            phase: closed ? 'ready' : 'partial',
            slot: String(baseIndex + index),
          },
        },
      };
    });
  };
}

export function widgetAnnouncement(text: string) {
  if (!text.includes('lsmui')) return text;
  return text.replace(
    /^ {0,3}(`{3,}|~{3,})lsmui(?:[ \t]+([^\r\n]*))?\r?\n[\s\S]*?^ {0,3}\1[ \t]*\r?$/gm,
    (_block, _fence, title) => title ?? '',
  );
}
