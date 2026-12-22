"""테스트용: 화면에 실제로 보이는 부분만 남긴다 (hidden 속성이 있는 요소는 뺀다)."""

from __future__ import annotations

from html.parser import HTMLParser

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}


class _Visible(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden_depth:
            if tag not in VOID:
                self._hidden_depth += 1
            return
        if any(k == "hidden" for k, _ in attrs) and tag not in VOID:
            self._hidden_depth = 1
            return
        self.out.append(self.get_starttag_text() or "")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._hidden_depth:
            self.out.append(self.get_starttag_text() or "")

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_depth:
            if tag not in VOID:
                self._hidden_depth -= 1
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.out.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")


def visible(html: str) -> str:
    parser = _Visible()
    parser.feed(html)
    parser.close()
    return "".join(parser.out)


class _BrowserForms(HTMLParser):
    """브라우저가 보낼 값으로 폼을 읽는다: 한 줄 칸은 줄바꿈이 지워지고 글상자는 CRLF가 된다."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[tuple[str, list[tuple[str, str]]]] = []
        self._fields: list[tuple[str, str]] | None = None
        self._area: tuple[str, list[str]] | None = None
        self._select: tuple[str, list[tuple[str, bool]]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self._fields = []
            if a.get("method") == "post":
                self.forms.append((a.get("action", ""), self._fields))
        if self._fields is None or "disabled" in a:
            return
        name = a.get("name", "")
        if tag == "input" and name:
            kind = a.get("type", "text")
            if kind in ("checkbox", "radio"):
                if "checked" in a:
                    self._fields.append((name, a.get("value", "on")))
            elif kind != "file":
                value = a.get("value", "")
                if kind != "hidden":
                    value = value.replace("\r", "").replace("\n", "")
                self._fields.append((name, value))
        elif tag == "textarea" and name:
            self._area = (name, [])
        elif tag == "select" and name:
            self._select = (name, [])
        elif tag == "option" and self._select is not None:
            self._select[1].append((a.get("value", ""), "selected" in a))

    def handle_data(self, data: str) -> None:
        if self._area is not None:
            self._area[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._fields is None:
            return
        if tag == "form":
            self._fields = None
        elif tag == "textarea" and self._area is not None:
            text = "".join(self._area[1]).replace("\r\n", "\n").removeprefix("\n")
            self._fields.append((self._area[0], text.replace("\n", "\r\n")))
            self._area = None
        elif tag == "select" and self._select is not None:
            name, options = self._select
            chosen = [v for v, on in options if on] or [v for v, _ in options[:1]]
            self._fields += [(name, v) for v in chosen[-1:]]
            self._select = None


def browser_forms(html: str) -> list[tuple[str, dict[str, list[str]]]]:
    """화면의 저장 폼: (주소, 브라우저가 그대로 보낼 값)."""
    parser = _BrowserForms()
    parser.feed(html)
    parser.close()
    out = []
    for action, fields in parser.forms:
        body: dict[str, list[str]] = {}
        for k, v in fields:
            body.setdefault(k, []).append(v)
        out.append((action, body))
    return out
