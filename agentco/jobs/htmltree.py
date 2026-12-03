"""A tiny, forgiving HTML tree (stdlib only) for reading job-alert emails.

Emails are hostile input: scripts/styles/comments are dropped, nothing is executed or fetched, and
the tree depth and size are capped so a malicious message cannot exhaust memory.
"""
from __future__ import annotations

from html.parser import HTMLParser

VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
BLOCK = {"p", "div", "tr", "td", "th", "table", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "br",
         "section", "article", "header", "footer", "center", "blockquote"}
SKIP = {"script", "style", "head", "title", "noscript", "template"}
MAX_NODES = 40_000
MAX_DEPTH = 200


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict | None = None, parent: "Node | None" = None):
        self.tag, self.attrs, self.children, self.parent = tag, attrs or {}, [], parent

    def iter(self):
        yield self
        for c in self.children:
            if isinstance(c, Node):
                yield from c.iter()

    def text(self) -> str:
        """Visible text; block elements and <br> become newlines."""
        out: list[str] = []

        def walk(n: "Node") -> None:
            for c in n.children:
                if isinstance(c, str):
                    out.append(c)
                else:
                    if c.tag in BLOCK:
                        out.append("\n")
                    walk(c)
                    if c.tag in BLOCK:
                        out.append("\n")
        walk(self)
        return "".join(out)

    def lines(self) -> list[str]:
        raw = self.text().replace("\xa0", " ")
        return [" ".join(l.split()) for l in raw.split("\n") if l.strip()]


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.cur = self.root
        self.depth = 0
        self.count = 0
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            if tag not in VOID:
                self.skip += 1
            return
        if self.skip or self.count > MAX_NODES:
            return
        self.count += 1
        node = Node(tag, {k: (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(node)
        if tag not in VOID and self.depth < MAX_DEPTH:
            self.cur = node
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        if tag in SKIP or self.skip:
            return
        if self.count <= MAX_NODES:
            self.count += 1
            self.cur.children.append(Node(tag, {k: (v or "") for k, v in attrs}, self.cur))

    def handle_endtag(self, tag):
        if tag in SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        n = self.cur
        while n is not self.root and n.tag != tag:      # close any unclosed children up to the matching tag
            n = n.parent
        if n is not self.root and n.tag == tag:
            self.cur = n.parent
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if not self.skip and data:
            self.cur.children.append(data)


def parse(html: str) -> Node:
    b = _Builder()
    try:
        b.feed(html or "")
        b.close()
    except Exception:  # malformed markup must never crash an import
        pass
    return b.root


def anchors(root: Node) -> list[Node]:
    return [n for n in root.iter() if n.tag == "a" and n.attrs.get("href")]
