import { createRenderer } from 'vue'

// Minimal host for the Node Vitest environment. Vue runs the SFCs, v-model and event handlers.
class ElementNode extends EventTarget {
  parent: ElementNode | null = null
  children: ElementNode[] = []
  props: Record<string, any> = {}
  checked = false
  selected = false
  value = ''
  constructor(public tag: string, public text = '') { super() }
  getRootNode(): ElementNode { return this.parent?.getRootNode() ?? this }
  get options() { return this.children.filter(c => c.tag === 'option') }
  get content(): string { return this.text + this.children.map(c => c.content).join('') }
  all(): ElementNode[] { return [this, ...this.children.flatMap(c => c.all())] }
}

const root = new ElementNode('root')
const body = new ElementNode('body')
const renderer = createRenderer<ElementNode, ElementNode>({
  createElement: tag => new ElementNode(tag),
  createText: text => new ElementNode('text', text),
  createComment: () => new ElementNode('comment'),
  setText: (node, text) => { node.text = text },
  setElementText: (node, text) => { node.text = text; node.children = [] },
  parentNode: node => node.parent,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
  querySelector: () => body,
  insert(node, parent, anchor) {
    node.parent = parent
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node)
  },
  remove(node) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
  },
  patchProp(node, key, _, value) {
    node.props[key] = value
    if (key === 'value') node.value = value
  },
})

export { ElementNode, renderer, root, body }
