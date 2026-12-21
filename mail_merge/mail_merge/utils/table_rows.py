"""Preserve simple row loops through the standard Document HTML sanitizer."""

import re
import secrets
from collections import Counter
from html.parser import HTMLParser

import frappe
from frappe import _


_START = re.compile(r"{%\s*for\s+[A-Za-z_]\w*\s+in\s+[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*%}")
_END = re.compile(r"{%\s*endfor\s*%}")
_BLOCK_TAG = re.compile(r"{%[-+]?\s*(for|if|elif|else|endif|endfor)\b(.*?)[-+]?%}", re.S)
_SECTIONS = {"table", "thead", "tbody", "tfoot"}
_TABLE_TAGS = _SECTIONS | {"tr", "td", "th", "caption"}


def _unsupported():
	frappe.throw(_("Diese Tabellensteuerung kann nicht sicher gespeichert werden. Bitte HTML + Jinja verwenden."))


class _TableParser(HTMLParser):
	"""Read source offsets before an HTML5 parser can foster-parent table text."""

	def __init__(self, source, *, convert_charrefs=False):
		super().__init__(convert_charrefs=convert_charrefs)
		self.inconsistent = False
		self.stack = []
		self.tables = self.rows = self.cells = 0
		self.feed(source)
		self.close()

	def handle_starttag(self, tag, attrs):
		if tag == "table":
			self.tables += 1
		if tag == "tr":
			self.rows += 1
		if tag in {"td", "th"}:
			self.cells += 1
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
		self.inconsistent = True


class _BlockPositions(_TableParser):
	"""Compare legacy row and cell controls without requiring them to be editable."""

	def __init__(self, source):
		self.table_blocks = Counter()
		self.outside_blocks = Counter()
		self.open_blocks = []
		self.text_parts = 0
		# HTMLParser splits text at literal '<' and can read x<limit as markup.
		# Escape only inside statements on this comparison copy. Decoding HTML
		# references once then gives one text node for either spelling of '<'.
		comparison = _BLOCK_TAG.sub(lambda match: match[0].replace("<", "&lt;"), source)
		super().__init__(comparison, convert_charrefs=True)

	def _position(self):
		# Compare the number of children within the same parent. A block
		# between cells must start and finish in the very same row.
		if not self.stack:
			return ("outside", self.tables), self.text_parts
		if self.stack[-1] == "tr":
			return ("row", self.tables, self.rows), self.cells
		return ("table", self.tables), self.rows

	def handle_data(self, data):
		if self.stack and self.stack[-1] in {"td", "th", "caption"}:
			return
		last = 0
		for match in _BLOCK_TAG.finditer(data):
			if data[last:match.start()].strip():
				self.text_parts += 1
			last = match.end()
			kind = match[1]
			tag = (kind, match[2].strip())
			parent, count = self._position()
			if kind in {"if", "for"}:
				self.open_blocks.append(([tag], parent, count))
			elif self.open_blocks:
				tags, start_parent, start_count = self.open_blocks[-1]
				tags.append(tag)
				if kind in {"else", "elif"}:
					continue
				self.open_blocks.pop()
				if start_parent != parent or kind != "end" + tags[0][0]:
					continue
				if self.stack and start_count < count:
					self.table_blocks[tuple(tags)] += 1
				elif not self.stack and start_count == count:
					self.outside_blocks[tuple(tags)] += 1
		if data[last:].strip():
			self.text_parts += 1


def _check_displaced_controls(old, source):
	if not old or old == source or "{%" not in old or "<table" not in old.lower():
		return
	before = _BlockPositions(old)
	if before.table_blocks:
		after = _BlockPositions(source)
		# A matching block must disappear from the table AND newly appear
		# empty outside a table. Existing copies and cell conditions are unrelated.
		lost = before.table_blocks - after.table_blocks
		moved = after.outside_blocks - before.outside_blocks
		if lost & moved:
			_unsupported()


class _Rows(_TableParser):
	def __init__(self, source):
		self.lines = [0] + [m.end() for m in re.finditer("\n", source)]
		self.controls = []
		super().__init__(source)
		if self.inconsistent:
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

		# Older editors may already have moved the control tags outside the table.
		previous = self.get_doc_before_save()
		_check_displaced_controls(previous and previous.get(field), source)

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
