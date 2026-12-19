import type { Parent, Root } from 'mdast';

// Only the full assistant Markdown pipeline installs this transform. Keep widget
// data out of syntax highlighting, word animations and executable code blocks.
export function remarkIntelligentUI() {
  return (tree: Root) => {
    function walk(parent: Parent) {
      parent.children.forEach((node, index) => {
        if (node.type === 'code' && node.lang === 'lsmui') {
          parent.children[index] = {
            type: 'paragraph',
            children: [],
            data: { hName: 'lsm-widget', hProperties: { source: node.value } },
          };
        } else if ('children' in node) {
          walk(node);
        }
      });
    }
    walk(tree);
  };
}
