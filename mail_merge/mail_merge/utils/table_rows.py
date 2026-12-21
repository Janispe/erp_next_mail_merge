"""Preserve simple row loops through the standard Document HTML sanitizer."""

import re
import secrets
from html.parser import HTMLParser

import frappe
from frappe import _


_START = re.compile(r"{%\s*for\s+[A-Za-z_]\w*\s+in\s+[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*%}")
_END = re.compile(r"{%\s*endfor\s*%}")
_EMPTY_BLOCK = re.compile(
	r"{%[-+]?\s*(for|if)\b[^%]*%}(?:\s|<[^>]*>)*{%[-+]?\s*end\1\b"
)
_SECTIONS = {"table", "thead", "tbody", "tfoot"}
_TABLE_TAGS = _SECTIONS | {"tr", "td", "th", "caption"}


def _unsupported():
	frappe.throw(_("Diese Tabellensteuerung kann nicht sicher gespeichert werden. Bitte HTML + Jinja verwenden."))


class _Rows(HTMLParser):
	"""Read source offsets before an HTML5 parser can foster-parent table text."""

	def __init__(self, source):
		super().__init__(convert_charrefs=False)
		self.lines = [0] + [m.end() for m in re.finditer("\n", source)]
		self.stack = []
		self.tables = self.rows = 0
		self.controls = []
		self.feed(source)
		self.close()

	def handle_starttag(self, tag, attrs):
		if tag == "table":
			self.tables += 1
		if tag == "tr":
			self.rows += 1
		if tag in _TABLE_TAGS:
			self.stack.append(tag)

	def handle_endtag(self, tag):
		if tag not in _TABLE_TAGS or not self.stack:
			return
		# HTMLParser does not synthesize optional end tags. Closing a row
		# also ends its last cell, and closing a section ends its last row.
		# Never match a closing tag against an enclosing table.
		for index in range(len(self.stack) - 1, -1, -1):
			if self.stack[index] == tag:
				del self.stack[index:]
				return
			if self.stack[index] == "table":
				break
		_unsupported()

	def handle_data(self, data):
		if not self.stack or self.stack[-1] in {"td", "th", "caption"}:
			return
		line, column = self.getpos()
		for match in re.finditer(r"{%", data):
			offset = self.lines[line - 1] + column + match.start()
			token = (_START if len(self.controls) % 2 == 0 else _END).match(data, match.start())
			if not token or self.stack[-1] not in _SECTIONS:
				_unsupported()
			self.controls.append((offset, token[0], self.tables, self.rows))

	def signature(self, source):
		if len(self.controls) % 2:
			_unsupported()
		for start, end in zip(self.controls[::2], self.controls[1::2]):
			body = source[start[0] + len(start[1]):end[0]].strip()
			if (
				start[2] != end[2]
				or end[3] != start[3] + 1
				or not re.fullmatch(r"<tr\b.*</tr\s*>", body, re.I | re.S)
			):
				_unsupported()
		return [control[1:] for control in self.controls]


class RichTextRows:
	"""Mixin for the two rich text documents only."""

	rich_text_field: str

	def _sanitize_content(self, *args, **kwargs):
		field = type(self).rich_text_field
		source = self.get(field)
		if self.content_type != "Textbaustein (Rich Text)" or not isinstance(source, str) or "{%" not in source:
			return super()._sanitize_content(*args, **kwargs)

		# Older editors may already have moved both tags outside the table.
		previous = self.get_doc_before_save()
		old = previous and previous.get(field)
		if old and _EMPTY_BLOCK.search(source) and re.search(r"{%[^%]*%}\s*<tr\b", old, re.I):
			_unsupported()

		if "<table" not in source.lower():
			return super()._sanitize_content(*args, **kwargs)
		rows = _Rows(source)
		if not rows.controls:
			return super()._sanitize_content(*args, **kwargs)

		expected = rows.signature(source)
		# Only ASCII whitespace stays in place in table insertion mode. Never
		# restore markup, arbitrary Jinja expressions or any part of the row.
		masked = source
		markers = {}
		for offset, token, *_ in reversed(rows.controls):
			bits = f"{secrets.randbits(96):096b}"
			marker = "\t" + bits.replace("0", " ").replace("1", "\t") + "\t"
			markers[marker] = token
			masked = masked[:offset] + marker + masked[offset + len(token):]
		self.set(field, masked)
		try:
			super()._sanitize_content(*args, **kwargs)
			clean = self.get(field)
			for marker, token in markers.items():
				if clean.count(marker) != 1:
					_unsupported()
				clean = clean.replace(marker, token)
			if _Rows(clean).signature(clean) != expected:
				_unsupported()
		except Exception:
			self.set(field, source)
			raise
		self.set(field, clean)
