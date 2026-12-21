from __future__ import annotations

import base64
from fnmatch import fnmatchcase
import json
import re
from typing import Any, Dict, List

import frappe
from frappe import _
from frappe.exceptions import DuplicateEntryError
from frappe.model.document import Document
from frappe.utils import cint, cstr, pretty_date, strip_html_tags
from jinja2 import Undefined
from jinja2.exceptions import TemplateError, TemplateRuntimeError

# Wrapper, der Print-Settings → pdf_generator respektiert (Chrome bzw. wkhtmltopdf).
# Muss derselbe sein wie im Serienbrief Durchlauf-Render, damit die Vorlagen-Preview
# pixel-für-pixel zur finalen PDF passt — frappe.utils.pdf.get_pdf ist hardcoded auf
# wkhtmltopdf und würde Spacing/Footer/Paged-Media anders rendern.
from mail_merge.mail_merge.utils.table_rows import RichTextRows
from mail_merge.mail_merge.utils.pdf_engine import render_pdf as get_pdf
from mail_merge.mail_merge.utils.serienbrief_fonts import (
	get_serienbrief_font_face_css,
	serienbrief_font_family,
)
from mail_merge.mail_merge.utils.serienbrief_pdf_form import read_file_url_bytes
from markupsafe import Markup, escape

from mail_merge.mail_merge.utils.jinja_source_sanitizer import sanitize_richtext_jinja_source
from mail_merge.mail_merge.utils.brand_print import apply_print_saving_brand_assets
from mail_merge.mail_merge.utils import textbaustein_versions, versioning
from mail_merge.mail_merge.utils.jinja_readonly import readonly_context, readonly_jenv
from mail_merge.mail_merge.utils.textbaustein_versions import normalize_fixed_versions
from mail_merge.mail_merge.utils.textbaustein_loader import (
	fixed_version_number,
	get_textbaustein,
	parse_fixed_versions,
)


class SerienbriefVorlage(RichTextRows, Document):
	rich_text_field = "content"

	def validate(self):
		previous = self.get_doc_before_save()
		if previous and previous.get("assistant_created"):
			self.assistant_created = 1
		content_type = (getattr(self, "content_type", "") or "").strip() or "Textbaustein (Rich Text)"
		self.content_type = content_type
		self._ensure_baustein_keys()
		self._ensure_variablenbelegungen()
		normalize_fixed_versions(self)
		if content_type == "HTML + Jinja":
			self.html_content = cstr(getattr(self, "html_content", "") or "")
			self.jinja_content = cstr(getattr(self, "jinja_content", "") or "")
			return

		# Prevent rich-text editor artifacts (nested placeholder spans, invisible chars)
		# from being persisted. This keeps templates stable across print/PDF rendering.
		if getattr(self, "content", None):
			self.content = sanitize_richtext_jinja_source(cstr(self.content))

	def _ensure_baustein_keys(self):
		seen: dict[str, int] = {}
		for row in self.get("textbausteine") or []:
			block_name = cstr(getattr(row, "baustein", None) or "").strip()
			if not block_name:
				continue
			current = cstr(getattr(row, "baustein_key", None) or "").strip()
			if current:
				seen[current] = seen.get(current, 0) + 1
				continue
			base = frappe.scrub(block_name) or "baustein"
			seen[base] = seen.get(base, 0) + 1
			row.baustein_key = base if seen[base] == 1 else f"{base}_{seen[base]}"

	def _ensure_variablenbelegungen(self):
		"""Normalisiert Profile und erzwingt eindeutige Namen/einen Standard."""
		known_variables = {
			frappe.scrub(cstr(getattr(row, "variable", "") or "").strip())
			for row in (self.get("variables") or [])
			if cstr(getattr(row, "variable", "") or "").strip()
		}
		seen: set[str] = set()
		standard_count = 0
		for row in self.get("variablenbelegungen") or []:
			label = cstr(getattr(row, "bezeichnung", "") or "").strip()
			if not label:
				frappe.throw(_("Jede Variablenbelegung benötigt eine Bezeichnung."))
			row.bezeichnung = label
			label_key = label.casefold()
			if label_key in seen:
				frappe.throw(_("Die Variablenbelegung „{0}“ ist mehrfach vorhanden.").format(label))
			seen.add(label_key)
			if cint(getattr(row, "ist_standard", 0)):
				standard_count += 1
			werte = _normalize_variablenbelegung_values(
				getattr(row, "werte", None), known_variables=known_variables
			)
			row.werte = frappe.as_json(werte) if werte else ""
		if standard_count > 1:
			frappe.throw(_("Es kann nur eine Variablenbelegung als Standard markiert sein."))

	def after_insert(self):
		_create_template_version(
			self,
			source=cstr(self.flags.get("version_source") or "Ausgangsstand"),
			label=cstr(self.flags.get("version_label") or ""),
			restored_from=cstr(self.flags.get("version_restored_from") or ""),
		)

	def on_update(self):
		_create_template_version(
			self,
			source=cstr(self.flags.get("version_source") or "Gespeichert"),
			label=cstr(self.flags.get("version_label") or ""),
			restored_from=cstr(self.flags.get("version_restored_from") or ""),
			force=bool(self.flags.get("force_template_version")),
		)

	def after_rename(self, old: str, new: str, merge: bool = False):
		# ``vorlage`` ist absichtlich ein Data-Feld: Historie verhindert dadurch
		# nicht das Loeschen einer Vorlage. Bei Umbenennung ziehen wir sie explizit mit.
		if not merge:
			versioning.rename_versions(TEMPLATE_VERSION_SPEC, old, new)


_VERSION_DOCTYPE = "Serienbrief Vorlagenversion"
_VERSION_SCALAR_FIELDS = (
	"title",
	"haupt_verteil_objekt",
	"kategorie",
	"favorite",
	"content_type",
	"content",
	"html_content",
	"jinja_content",
	"content_position",
	"pfad_zuordnung",
	"variablen_werte",
	"inline_baustein_pfade",
	"inline_baustein_werte",
	"description",
)
_VERSION_CHILD_FIELDS = ("variables", "variablenbelegungen", "textbausteine")


def _snapshot_content(snapshot: Dict[str, Any]) -> str:
	if cstr(snapshot.get("content_type")).strip() == "HTML + Jinja":
		return "\n".join(
			part for part in (
				cstr(snapshot.get("jinja_content") or ""),
				cstr(snapshot.get("html_content") or ""),
			) if part.strip()
		)
	return cstr(snapshot.get("content") or "")


def _snapshot_json_value(snapshot: Dict[str, Any], fieldname: str) -> Any:
	raw = snapshot.get(fieldname)
	if raw in (None, ""):
		return {}
	try:
		parsed = frappe.parse_json(raw) if isinstance(raw, str) else raw
	except Exception:
		return raw
	return parsed if parsed not in (None, "") else {}


def _snapshot_change_sections(before: Dict[str, Any] | None, after: Dict[str, Any]) -> List[str]:
	if not before:
		return [_("Ausgangsstand")]
	sections: List[str] = []
	if _snapshot_content(before) != _snapshot_content(after):
		sections.append(_("Inhalt"))
	if before.get("variables") != after.get("variables") or any(
		_snapshot_json_value(before, field) != _snapshot_json_value(after, field)
		for field in ("pfad_zuordnung", "variablen_werte")
	):
		sections.append(_("Variablen"))
	if before.get("variablenbelegungen") != after.get("variablenbelegungen"):
		sections.append(_("Variablenbelegungen"))
	if before.get("textbausteine") != after.get("textbausteine") or any(
		_snapshot_json_value(before, field) != _snapshot_json_value(after, field)
		for field in ("inline_baustein_pfade", "inline_baustein_werte", "baustein_versionen")
	):
		sections.append(_("Bausteine"))
	if before.get("title") != after.get("title"):
		sections.append(_("Titel"))
	settings = (
		"haupt_verteil_objekt", "kategorie", "favorite", "content_type",
		"content_position", "description",
	)
	if any(before.get(field) != after.get(field) for field in settings):
		sections.append(_("Einstellungen"))
	return sections or [_("Keine inhaltliche Aenderung")]


def _template_bill_fields(doc) -> Dict[str, Any]:
	"""Baustein-Stueckliste der Version; bewusst nicht Teil des Snapshot-Hashes.

	Sonst wuerde jede Baustein-Aenderung die Vorlage als geaendert erscheinen lassen.
	"""
	from mail_merge.mail_merge.utils.textbaustein_versions import textbaustein_bill

	try:
		bill = textbaustein_bill(doc)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Vorlagenversion {doc.name}: Baustein-Stueckliste fehlt")
		return {}
	return {"textbaustein_versionen": json.dumps(bill, ensure_ascii=False, separators=(",", ":"))}


TEMPLATE_VERSION_SPEC = versioning.VersionSpec(
	doctype="Serienbrief Vorlage",
	version_doctype=_VERSION_DOCTYPE,
	owner_field="vorlage",
	scalar_fields=_VERSION_SCALAR_FIELDS,
	child_fields=_VERSION_CHILD_FIELDS,
	change_sections=_snapshot_change_sections,
	extra_version_fields=_template_bill_fields,
	optional_scalar_fields=("baustein_versionen", "assistant_created"),
	non_live_sources=("KI-Vorschlag",),
)


def _version_doctype_available() -> bool:
	return versioning.version_doctype_available(TEMPLATE_VERSION_SPEC)


def _build_template_snapshot(doc) -> Dict[str, Any]:
	"""Serialisiert den vollstaendigen, wiederherstellbaren Editorzustand."""
	return versioning.build_snapshot(TEMPLATE_VERSION_SPEC, doc)


_snapshot_json = versioning.snapshot_json
_snapshot_hash = versioning.snapshot_hash
_can_coalesce_template_version = versioning.can_coalesce


def _parse_version_snapshot(raw: str | Dict[str, Any] | None) -> Dict[str, Any]:
	return versioning.parse_snapshot(TEMPLATE_VERSION_SPEC, raw)


def _create_template_version(
	doc,
	*,
	source: str = "Gespeichert",
	label: str = "",
	restored_from: str = "",
	force: bool = False,
):
	"""Legt Meilensteine an und fasst schnelle, unbenannte Speicherungen zusammen."""
	return versioning.create_version(
		TEMPLATE_VERSION_SPEC,
		doc,
		source=source,
		label=label,
		restored_from=restored_from,
		force=force,
	)

def _get_block_template_source(block_doc) -> str:
	content_type = (getattr(block_doc, "content_type", "") or "").strip() or "Textbaustein (Rich Text)"
	if content_type == "PDF Formular":
		title = cstr(getattr(block_doc, "title", "") or getattr(block_doc, "name", "") or "PDF-Formular")
		pages = cstr(getattr(block_doc, "pdf_pages", "") or "").strip()
		page_hint = f" ({pages})" if pages else ""
		return (
			f'<div class="serienbrief-pdf-placeholder" data-block="{cstr(getattr(block_doc, "name", "") or "")}">'
			f"{_('PDF-Formular')}: {escape(title)}{escape(page_hint)}</div>"
		)
	if content_type == "HTML + Jinja":
		parts = [
			cstr(getattr(block_doc, "jinja_content", "") or ""),
			cstr(getattr(block_doc, "html_content", "") or ""),
		]
		return "\n".join([p for p in parts if p.strip()])

	return cstr(getattr(block_doc, "text_content", "") or "")


def _get_template_template_source(template_doc) -> str:
	content_type = (getattr(template_doc, "content_type", "") or "").strip() or "Textbaustein (Rich Text)"
	if content_type == "HTML + Jinja":
		parts = [
			cstr(getattr(template_doc, "jinja_content", "") or ""),
			cstr(getattr(template_doc, "html_content", "") or ""),
		]
		return "\n".join([p for p in parts if p.strip()])

	return sanitize_richtext_jinja_source(cstr(getattr(template_doc, "content", "")).strip())


def _build_pfad_footer_html(template_doc) -> str:
	"""Baut die gleiche Pfad-Zeile wie der Print-Format-Footer aus install.py.

	Format: ``Kategorie / Subkategorie / ... / Vorlagentitel`` — wird in der
	HTML-Preview unten angezeigt, damit das visuelle Layout dem späteren PDF
	entspricht. Ohne template_doc oder ohne Kategorie/Titel: leerer String.
	"""
	if not template_doc:
		return ""
	chain: list[str] = []
	current = cstr(getattr(template_doc, "kategorie", "") or "").strip()
	for _idx in range(20):
		if not current:
			break
		try:
			kat = frappe.get_cached_doc("Serienbrief Kategorie", current)
		except frappe.DoesNotExistError:
			break
		title = cstr(getattr(kat, "title", "") or current)
		chain.append(title)
		current = cstr(getattr(kat, "parent_serienbrief_kategorie", "") or "").strip()
	chain.reverse()
	tail = cstr(getattr(template_doc, "title", "") or "").strip()
	if tail:
		chain.append(tail)
	if not chain:
		return ""
	return (
		'<div class="hv-preview-pfad-footer">'
		+ frappe.utils.escape_html(" / ".join(chain))
		+ "</div>"
	)


def _wrap_preview_html(body_html: str, template_doc=None) -> str:
	styles = (get_serienbrief_font_face_css() + """
		body {
			font-family: __HV_SERIENBRIEF_FONT_FAMILY__;
			color: #222;
			font-size: 11pt;
			margin: 24px;
		}
		.hv-preview-field {
			background: #fff2a8;
			border-radius: 2px;
			padding: 0 2px;
		}
		.serienbrief-page {
			min-height: 260mm;
			padding: 0;
		}
		/* Konsistent zur Print-CSS (siehe install.py, serienbrief_durchlauf.py):
		   Kein Default-margin auf <p>, sodass aufeinanderfolgende Zeilen kompakt
		   rendern (z.B. Adressblöcke). Leerzeilen kommen durch <p>&nbsp;</p>. */
		.serienbrief-page p {
			margin: 0;
			line-height: 1.35;
		}
		.serienbrief-block {
			margin-bottom: 12px;
		}
		.serienbrief-block:last-child {
			margin-bottom: 0;
		}
		.serienbrief-pdf-placeholder {
			border: 1px dashed #999;
			background: #f6f6f6;
			color: #444;
			padding: 8px 10px;
			margin: 10px 0;
			font-size: 9.5pt;
		}
		/* Pfad-Footer: gleicher Style wie der PDF-Footer aus install.py
		   (footer_html), damit Vorschau und PDF visuell übereinstimmen. */
		.hv-preview-pfad-footer {
			margin-top: 24px;
			padding: 6px 0 8px;
			border-top: 1px solid #e6ebf1;
			font-size: 8pt;
			color: #a0a8b3;
			text-align: center;
			font-family: Arial, Helvetica, sans-serif;
			line-height: 1.4;
		}
	""").replace("__HV_SERIENBRIEF_FONT_FAMILY__", serienbrief_font_family())

	pfad_html = _build_pfad_footer_html(template_doc)

	return f"""<!DOCTYPE html>
<html>
	<head>
		<meta charset="utf-8">
		<style>{styles}</style>
	</head>
	<body>
		<div class="serienbrief-page">{body_html}</div>
		{pfad_html}
	</body>
</html>"""


def _preview_value_from_path(path: str) -> str:
	label = cstr(path or "").strip()
	if not label:
		return "Beispielwert"

	key = label.lower()
	if "salutation" in key or "anrede" in key:
		return "Herr"
	if "first_name" in key:
		return "Max"
	if "last_name" in key:
		return "Mustermann"
	if "datum" in key or "date" in key:
		return "31.12.2024"
	if "plz" in key:
		return "12345"
	if "ort" in key:
		return "Musterstadt"
	if "strasse" in key or "street" in key:
		return "Musterstrasse 12"
	if "adresse" in key or "address" in key:
		return "Musterstrasse 12, 12345 Musterstadt"
	if "name" in key:
		return "Max Mustermann"
	if "email" in key:
		return "max.mustermann@example.de"
	if "telefon" in key or "phone" in key or key.endswith("tel"):
		return "0123 456789"
	if "betrag" in key or "summe" in key or "preis" in key or "kosten" in key or "miete" in key:
		return "1.234,56 EUR"
	if "anteil" in key:
		return "75"
	if "beschreibung" in key or "text" in key or "notiz" in key:
		return f"Beispieltext fuer {label}"

	return "Beispielwert"


def _preview_path_segments(path: str) -> list[str]:
	segments: list[str] = []
	for raw in [seg.strip() for seg in cstr(path or "").split(".") if seg.strip()]:
		match = re.match(r"^([^\[\]]+)((?:\[[^\]]+\])*)$", raw)
		if not match:
			segments.append(raw)
			continue
		head = match.group(1).strip()
		if head:
			segments.append(head)
		for idx in re.findall(r"\[([^\]]+)\]", match.group(2) or ""):
			idx = idx.strip()
			if idx:
				segments.append(idx)
	return segments


def _coerce_preview_value(raw: Any, value_type: str | None) -> Any:
	value_type = cstr(value_type or "Text").strip() or "Text"
	if raw is None:
		raw = ""
	if value_type == "JSON":
		text = cstr(raw).strip()
		if not text:
			return None
		try:
			return json.loads(text)
		except Exception:
			return text
	if value_type == "Zahl":
		text = cstr(raw).strip().replace(".", "").replace(",", ".")
		if not text:
			return 0
		try:
			number = float(text)
		except Exception:
			return raw
		return int(number) if number.is_integer() else number
	if value_type == "Bool":
		return bool(cint(raw))
	return cstr(raw)


def _assign_preview_tree(container: dict | list, segments: list[str], value: Any) -> None:
	if not segments:
		return
	head = segments[0]
	last = len(segments) == 1

	if isinstance(container, list):
		if not head.isdigit():
			return
		idx = int(head)
		while len(container) <= idx:
			container.append(None)
		if last:
			container[idx] = value
			return
		next_is_index = segments[1].isdigit()
		if not isinstance(container[idx], (dict, list)):
			container[idx] = [] if next_is_index else {}
		_assign_preview_tree(container[idx], segments[1:], value)
		return

	if last:
		container[head] = value
		return

	next_is_index = segments[1].isdigit()
	if head not in container or not isinstance(container[head], (dict, list)):
		container[head] = [] if next_is_index else {}
	_assign_preview_tree(container[head], segments[1:], value)


class SplitPreviewNode:
	def __init__(
		self,
		doctype: str | None = None,
		name: str | None = None,
		path: str | None = None,
		children: dict[str, Any] | None = None,
	):
		self._mail_merge_preview_mock = True
		self._preview_path = cstr(path or doctype or "objekt").strip() or "objekt"
		self._children: dict[str, Any] = {}
		self.doctype = doctype or "Preview Object"
		self.name = name or "PREVIEW-0001"
		for key, value in (children or {}).items():
			key = cstr(key)
			self._children[key] = _build_preview_node_value(
				value,
				f"{self._preview_path}.{key}" if self._preview_path else key,
			)
		if "doctype" in self._children:
			self.doctype = cstr(self._children["doctype"] or self.doctype)
		if "name" in self._children:
			self.name = cstr(self._children["name"] or self.name)

	def __getattr__(self, name):
		if name in self._children:
			return self._children[name]
		return SplitPreviewUndefined(name=f"{self._preview_path}.{name}")

	def __getitem__(self, key):
		key = cstr(key)
		if key in self._children:
			return self._children[key]
		return SplitPreviewUndefined(name=f"{self._preview_path}.{key}")

	def get(self, key, default=None):
		return self._children.get(cstr(key), default)

	def as_dict(self) -> dict[str, Any]:
		return {"doctype": self.doctype, "name": self.name, **self._children}

	def __bool__(self) -> bool:
		return True

	def __str__(self) -> str:
		title = self._children.get("title") or self._children.get("display_name")
		return cstr(title or self.name or _preview_value_from_path(self._preview_path))

	def __html__(self) -> str:
		return str(self)


def _build_preview_node_value(value: Any, path: str) -> Any:
	if isinstance(value, dict):
		doctype = cstr(value.get("doctype") or "").strip() or None
		name = cstr(value.get("name") or "").strip() or None
		return SplitPreviewNode(doctype=doctype, name=name, path=path, children=value)
	if isinstance(value, list):
		return [
			_build_preview_node_value(item, f"{path}[{idx}]")
			for idx, item in enumerate(value)
		]
	return value


def _load_preview_profile_rows(template_doc=None) -> list[dict[str, Any]]:
	if not template_doc or not frappe.db.exists("DocType", "Serienbrief Beispielobjekt"):
		return []
	target_doctype = cstr(getattr(template_doc, "haupt_verteil_objekt", "") or "").strip()
	if not target_doctype:
		return []
	template_name = cstr(getattr(template_doc, "name", "") or "").strip()
	try:
		rows = frappe.get_all(
			"Serienbrief Beispielobjekt",
			filters={"enabled": 1, "target_doctype": target_doctype},
			fields=["name", "template", "priority", "modified"],
			order_by="priority desc, modified desc",
			limit=50,
		)
	except Exception:
		return []

	exact = [row for row in rows if template_name and cstr(row.get("template")) == template_name]
	generic = [row for row in rows if not cstr(row.get("template"))]
	return exact or generic[:1]


def _load_preview_profile_values(template_doc=None) -> tuple[dict[str, Any], dict[str, Any]]:
	object_tree: dict[str, Any] = {}
	context_values: dict[str, Any] = {}
	rows = _load_preview_profile_rows(template_doc)
	if not rows:
		return object_tree, context_values

	try:
		profile = frappe.get_cached_doc("Serienbrief Beispielobjekt", rows[0]["name"])
	except Exception:
		return object_tree, context_values

	for row in profile.get("werte") or []:
		segments = _preview_path_segments(getattr(row, "pfad", None))
		if not segments:
			continue
		value = _coerce_preview_value(getattr(row, "wert", None), getattr(row, "wert_typ", None))
		root = segments[0]
		if root in {"objekt", "__self__"}:
			_assign_preview_tree(object_tree, segments[1:], value)
		elif root in {"serienbrief", "outputs"}:
			target = context_values.setdefault(root, {})
			if isinstance(target, dict):
				_assign_preview_tree(target, segments[1:], value)
		elif root in {"datum", "datum_iso"}:
			context_values[root] = value
		else:
			_assign_preview_tree(object_tree, segments, value)

	return object_tree, context_values


class SplitPreviewUndefined(Undefined):
	_mail_merge_preview_mock = True

	def _path(self) -> str:
		return cstr(getattr(self, "_undefined_name", "") or "").strip()

	def _derive(self, name) -> "SplitPreviewUndefined":
		base = self._path()
		suffix = cstr(name or "").strip()
		if base and suffix:
			path = f"{base}.{suffix}"
		elif base:
			path = base
		else:
			path = suffix
		return self.__class__(name=path)

	def __str__(self) -> str:
		return _preview_value_from_path(self._path())

	def __html__(self) -> str:
		return _preview_value_from_path(self._path())

	def __iter__(self):
		return iter([self._derive("item1"), self._derive("item2")])

	def __len__(self) -> int:
		return 2

	def __bool__(self) -> bool:
		return True

	def __getattr__(self, name):
		return self._derive(name)

	def __getitem__(self, key):
		return self._derive(key)

	def __call__(self, *args, **kwargs):
		return self._derive("call")

	def __add__(self, other):
		return f"{self}{other}"

	def __radd__(self, other):
		return f"{other}{self}"

	def __int__(self) -> int:
		return 123

	def __float__(self) -> float:
		return 123.45


class SplitPreviewDummy:
	def __init__(self, doctype: str | None = None, name: str | None = None):
		self._mail_merge_preview_mock = True
		self.doctype = doctype or "Dummy"
		self.name = name or "DUMMY-0001"

	def __getattr__(self, name):
		return SplitPreviewUndefined(name=f"{self.doctype}.{name}")

	def __getitem__(self, key):
		return SplitPreviewUndefined(name=f"{self.doctype}.{key}")

	def __bool__(self) -> bool:
		return True


class SplitPreviewContact:
	def __init__(self):
		self._mail_merge_preview_mock = True
		self.doctype = "Contact"
		self.name = "CONTACT-0001"
		self.salutation = "Herr"
		self.anrede = "Herr"
		self.first_name = "Max"
		self.last_name = "Mustermann"

	def __getattr__(self, name):
		return SplitPreviewUndefined(name=f"Contact.{name}")

	def __getitem__(self, key):
		return SplitPreviewUndefined(name=f"Contact.{key}")

	def __bool__(self) -> bool:
		return True


class SplitPreviewAddress:
	def __init__(self):
		self._mail_merge_preview_mock = True
		self.doctype = "Address"
		self.name = "ADDR-0001"
		self.address_line1 = "Tristanstr. 4"
		self.pincode = "14109"
		self.city = "Berlin"

	def __getattr__(self, name):
		return SplitPreviewUndefined(name=f"Address.{name}")

	def __getitem__(self, key):
		return SplitPreviewUndefined(name=f"Address.{key}")

	def __bool__(self) -> bool:
		return True


class SplitPreviewObject:
	def __init__(
		self,
		contact: SplitPreviewContact,
		address: SplitPreviewAddress,
		doctype: str | None = None,
	):
		self._mail_merge_preview_mock = True
		self.doctype = cstr(doctype or "").strip() or "DocType"
		self.name = "PREVIEW-0001"
		self.title = "Beispielobjekt"
		self.contact = contact
		self.customer = contact
		self.address = address

	def __getattr__(self, name):
		return SplitPreviewUndefined(name=f"{self.doctype}.{name}")

	def __getitem__(self, key):
		return SplitPreviewUndefined(name=f"{self.doctype}.{key}")

	def __bool__(self) -> bool:
		return True


_SPLIT_PREVIEW_MOCK_TYPES: tuple[type, ...] = (
	SplitPreviewNode,
	SplitPreviewUndefined,
	SplitPreviewDummy,
	SplitPreviewContact,
	SplitPreviewAddress,
	SplitPreviewObject,
)


def _has_split_preview_mock(value) -> bool:
	"""Recursive: enthaelt value irgendwo einen SplitPreview*-Mock?"""
	if isinstance(value, _SPLIT_PREVIEW_MOCK_TYPES):
		return True
	if isinstance(value, dict):
		return any(_has_split_preview_mock(v) for v in value.values()) or any(
			_has_split_preview_mock(k) for k in value.keys()
		)
	if isinstance(value, (list, tuple, set)):
		return any(_has_split_preview_mock(v) for v in value)
	return False


class SplitPreviewFrappeDB:
	"""Mock-Wrapper um ``frappe.db`` fuer den Split-Preview-Render.

	Wenn eine Vorlage ``frappe.db.get_all("X", filters={"y": objekt.parent})``
	o.ae. macht und ``objekt.parent`` ist ein SplitPreview*-Mock, wirft die
	echte Frappe-DB ``ValueError: Unsupported filters type``. Hier fangen wir
	Aufrufe ab, bei denen die Args Mock-Werte enthalten, und liefern
	sichere Defaults statt zu crashen. Echte Aufrufe (ohne Mock-Werte) gehen
	durch zur richtigen DB.
	"""

	_MOCK_DEFAULTS: dict[str, object] = {
		"get_all": [],
		"get_list": [],
		"get_value": None,
		"get_single_value": None,
		"get_values": [],
		"exists": False,
		"count": 0,
		"sql": [],
		"sql_list": [],
		"sql_ddl": None,
		"set_value": None,
	}

	def __init__(self, preview_root=None):
		self._preview_root = preview_root

	def _value_from_preview_doc(self, doc, fieldname, as_dict: bool = False):
		if doc is None or fieldname in (None, ""):
			return None
		if isinstance(fieldname, (list, tuple)):
			values = {cstr(field): getattr(doc, cstr(field), None) for field in fieldname}
			return frappe._dict(values) if as_dict else tuple(values.values())
		value = getattr(doc, cstr(fieldname), None)
		return frappe._dict({cstr(fieldname): value}) if as_dict else value

	def get_value(self, doctype, filters=None, fieldname=None, *args, **kwargs):
		if _has_split_preview_mock(filters):
			return self._value_from_preview_doc(filters, fieldname, bool(kwargs.get("as_dict")))
		return frappe.db.get_value(doctype, filters, fieldname, *args, **kwargs)

	def __getattr__(self, name):
		if name == "get_value":
			return self.get_value
		attr = getattr(frappe.db, name)
		if not callable(attr) or name not in self._MOCK_DEFAULTS:
			return attr
		default = self._MOCK_DEFAULTS[name]

		def _wrapped(*args, **kwargs):
			if _has_split_preview_mock(args) or _has_split_preview_mock(kwargs):
				return default
			return attr(*args, **kwargs)

		return _wrapped


class SplitPreviewFrappeProxy:
	"""Proxy fuer ``frappe`` im Split-Preview-Context.

	Whitelisted Aufrufe (``get_doc``, ``get_cached_doc``) liefern
	SplitPreviewDummy. ``db`` faengt Mock-Filter-Args ab. Alles andere geht
	durch zum echten ``frappe``.
	"""

	def __init__(self, preview_root=None):
		self._preview_root = preview_root
		self._db = SplitPreviewFrappeDB(preview_root=preview_root)

	def __getattr__(self, name):
		if name == "get_doc":
			return self.get_doc
		if name == "get_cached_doc":
			return self.get_cached_doc
		if name == "throw":
			return self.throw
		if name == "db":
			return self._db
		return getattr(frappe, name)

	def get_doc(self, doctype, name=None, *args, **kwargs):
		if _has_split_preview_mock(name):
			return name
		return SplitPreviewDummy(cstr(doctype), cstr(name) if name else None)

	def get_cached_doc(self, doctype, name=None, *args, **kwargs):
		if _has_split_preview_mock(name):
			return name
		return SplitPreviewDummy(cstr(doctype), cstr(name) if name else None)

	def throw(self, msg=None, *args, **kwargs):
		raise TemplateRuntimeError(cstr(msg or _("Preview-Fehler")))


def _split_preview_context(druck_schwarz_weiss: bool = False, template_doc=None) -> Dict[str, Any]:
	kontakt = SplitPreviewContact()
	address = SplitPreviewAddress()
	profile_tree, context_values = _load_preview_profile_values(template_doc)
	if profile_tree:
		target_doctype = cstr(getattr(template_doc, "haupt_verteil_objekt", "") or "").strip()
		objekt = SplitPreviewNode(
			doctype=target_doctype or "Preview Object",
			name=cstr(profile_tree.get("name") or "").strip() or "PREVIEW-0001",
			path="objekt",
			children=profile_tree,
		)
	else:
		target_doctype = cstr(getattr(template_doc, "haupt_verteil_objekt", "") or "").strip()
		objekt = SplitPreviewObject(kontakt, address, doctype=target_doctype)
	context = {
		"objekt": objekt,
		"datum": "31.12.2024",
		"datum_iso": "2024-12-31",
		"druck_schwarz_weiss": bool(druck_schwarz_weiss),
		"serienbrief": frappe._dict(
			titel="Beispiel Serienbrief",
			title="Beispiel Serienbrief",
			name="VORSCHAU",
			index=1,
			count=1,
			durchlauf_name="VORSCHAU",
			werte=frappe._dict(frist="31.12.2024"),
		),
		"outputs": frappe._dict(),
		# Der Split-Preview benutzt den normalen Durchlauf-Renderer. Nur diese
		# beiden Hooks unterscheiden die Darstellung lückenhafter Mock-Daten von
		# echten Dokumenten (gelbe Beispielwerte statt harter Pfadfehler).
		"_serienbrief_finalize": _split_preview_finalize_value,
		"_serienbrief_on_unresolvable": _split_preview_token_fallback,
		# Frappe-Proxy fuer Vorlagen, die ``frappe.db.get_all/get_value/exists/...``
		# direkt aufrufen. Mit Mock-Args (z.B. ``filters={"x": objekt.parent}``)
		# liefert der Proxy sichere Defaults statt zu crashen.
		"frappe": SplitPreviewFrappeProxy(preview_root=objekt),
	}
	for key in ("datum", "datum_iso"):
		if key in context_values:
			context[key] = context_values[key]
	if isinstance(context_values.get("serienbrief"), dict):
		context["serienbrief"].update(context_values["serienbrief"])
	if isinstance(context_values.get("outputs"), dict):
		context["outputs"].update(context_values["outputs"])
	return context


def _render_split_preview_html(
	html: str,
	druck_schwarz_weiss: bool = False,
	template_doc=None,
) -> str:
	"""Render with ``StrictUndefined`` als root-undefined, sodass eine im
	Context fehlende Variable (Tippfehler in der Vorlage) sofort einen
	Fehler wirft. Sub-Attribute auf den Beispiel-Klassen (SplitPreviewContact,
	SplitPreviewAddress, …) bleiben über deren ``__getattr__`` SplitPreview-
	Undefined und werden vom finalize-Hook als gelb hervorgehobener
	Beispielwert gerendert. Fehler werden bewusst NICHT geschluckt — sie
	sollen in der Live-Preview als Status-Meldung sichtbar sein.

	``{{$ pfad $}}``-Tokens werden vor Jinja durch den Resolver aufgelöst;
	bei Mock-Lücken liefert der Fallback einen gelb hervorgehobenen
	Beispielwert.
	"""
	from jinja2 import StrictUndefined
	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		_preprocess_simple_paths,
	)

	if not html:
		return html
	env = readonly_jenv(
		undefined=StrictUndefined, finalize=_split_preview_finalize_value,
		autoescape=bool(template_doc and template_doc.get("assistant_created")),
	)
	ctx = _split_preview_context(
		druck_schwarz_weiss=druck_schwarz_weiss,
		template_doc=template_doc,
	)
	if template_doc and template_doc.get("assistant_created"):
		ctx["_serienbrief_assistant_content"] = True
	sanitized = sanitize_richtext_jinja_source(html)
	preprocessed = _preprocess_simple_paths(
		sanitized, ctx, on_unresolvable=_split_preview_token_fallback
	)
	try:
		rendered = apply_print_saving_brand_assets(
			env.from_string(preprocessed).render(readonly_context(env, ctx)),
			druck_schwarz_weiss,
		)
		if ctx.get("_serienbrief_assistant_content"):
			from mail_merge.mail_merge.utils.assistant_templates import validate_passive_html

			validate_passive_html(rendered)
		return rendered
	except TemplateError as exc:
		# StrictUndefined wirft bei undefinierten Root-Variablen / Syntaxfehlern.
		# Im Live-Preview als Inline-Fehler markieren statt 500 zu werfen.
		return _split_preview_error_marker(exc)
	except Exception as exc:
		# Safety-Net: alles andere (ValueError aus frappe.db, Type-Fehler aus
		# Filter-Aufrufen mit Mock-Werten, etc.) ebenfalls als Inline-Marker
		# rendern. Lieber eine sichtbare Fehler-Stelle als ein 500er, das die
		# komplette Vorschau zerstoert.
		return _split_preview_error_marker(exc)


def _render_split_preview_source(
	source: str,
	extra_context: Dict[str, Any] | None = None,
	druck_schwarz_weiss: bool = False,
	template_doc=None,
) -> str:
	"""Render a single Jinja source (baustein or standard text) with the split preview context,
	optionally overlayed with preview defaults for the currently-rendered block.

	Strict-Mode: Root-Variablen, die nicht im Context vorkommen, werfen sofort.
	Beispielwerte für definierte Sub-Attribute kommen weiter aus den
	SplitPreview-Klassen (siehe ``_render_split_preview_html``).

	Vor dem Jinja-Rendering werden ``{{$ pfad $}}``-Platzhalter durch den
	Resolver aufgelöst — analog zum echten Render-Pfad. Bei nicht
	auflösbaren Pfaden (Mock-Lücken) liefert der Fallback einen
	Beispielwert mit gelbem Highlight, statt die Vorschau abzubrechen.
	"""
	from jinja2 import StrictUndefined
	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		_preprocess_simple_paths,
	)

	if not source:
		return source
	env = readonly_jenv(
		undefined=StrictUndefined, finalize=_split_preview_finalize_value,
		autoescape=bool(template_doc and template_doc.get("assistant_created")),
	)
	ctx = _split_preview_context(
		druck_schwarz_weiss=druck_schwarz_weiss,
		template_doc=template_doc,
	)
	if extra_context:
		ctx.update(extra_context)
	if template_doc and template_doc.get("assistant_created"):
		ctx["_serienbrief_assistant_content"] = True
	sanitized = sanitize_richtext_jinja_source(source)
	preprocessed = _preprocess_simple_paths(
		sanitized, ctx, on_unresolvable=_split_preview_token_fallback
	)
	try:
		rendered = apply_print_saving_brand_assets(
			env.from_string(preprocessed).render(readonly_context(env, ctx)),
			druck_schwarz_weiss,
		)
		if ctx.get("_serienbrief_assistant_content"):
			from mail_merge.mail_merge.utils.assistant_templates import validate_passive_html

			validate_passive_html(rendered)
		return rendered
	except TemplateError as exc:
		# StrictUndefined wirft bei undefinierten Root-Variablen / Syntaxfehlern.
		# Im Live-Preview als Inline-Fehler markieren statt 500 zu werfen.
		return _split_preview_error_marker(exc)
	except Exception as exc:
		# Safety-Net: alles andere (ValueError aus frappe.db, Type-Fehler aus
		# Filter-Aufrufen mit Mock-Werten, etc.) ebenfalls als Inline-Marker
		# rendern. Lieber eine sichtbare Fehler-Stelle als ein 500er, das die
		# komplette Vorschau zerstoert.
		return _split_preview_error_marker(exc)


def _split_preview_token_fallback(path: str, exc: Exception | None) -> str:
	"""Im Live-Preview: Token mit nicht-auflösbarem Pfad durch einen
	Beispielwert mit gelbem Highlight ersetzen — konsistent zur
	SplitPreviewUndefined-Optik.
	"""
	preview_value = _preview_value_from_path(path)
	return f'<span class="hv-preview-field">{preview_value}</span>'


def _split_preview_error_marker(exc: Exception) -> str:
	"""Im Live-Preview: einen Jinja-Render-Fehler (undefinierte Root-Variable,
	Syntaxfehler) NICHT als HTTP-500 propagieren, sondern als rot
	hervorgehobene Inline-Meldung in die Vorschau rendern.

	So bleibt die restliche Vorschau sichtbar und der Autor sieht direkt an
	Ort und Stelle, welcher Baustein/Token kaputt ist — analog zum echten
	Render-Pfad (``_render_serienbrief_template``), der den ``UndefinedError``
	in eine lesbare ``Fehlendes Feld``-Meldung übersetzt.

	Anders als ``SplitPreviewUndefined`` (gelber Beispielwert für definierte
	Sub-Attribute) markiert das hier echte Fehler rot — Root-Variablen laufen
	bewusst gegen ``StrictUndefined``, damit Tippfehler sichtbar werden.
	"""
	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		_humanize_jinja_error,
	)

	raw = str(exc) or _("Unbekannter Vorlagenfehler")
	human = _humanize_jinja_error(raw)
	# ``human`` kann kontrolliertes HTML enthalten (z.B. <code>…</code>); für das
	# title-Attribut die Markup-freie Variante verwenden.
	plain = strip_html_tags(human) if human else raw
	return (
		f'<span class="hv-preview-error" title="{escape(plain)}">'
		f'⚠ {_("Vorlagenfehler")}: {human}</span>'
	)


def _lookup_inline_key(store, raw_key):
	# Inline-Werte und -Pfade koennen mit raw varname ODER scrub(varname) als
	# Key persistiert sein (aelterer Editor-State, importierte Daten).
	# Helfer probiert beide Varianten. Returns (value, found).
	#
	# Reihenfolge: scrub-first, dann raw — analog zum Durchlauf-Render
	# (_apply_block_variables in serienbrief_durchlauf.py Z.1282-1294).
	# Wenn beide Keys im JSON drin sind, gewinnt scrub. So liefert die
	# Vorschau garantiert denselben Wert wie der echte PDF-Render.
	if not isinstance(store, dict) or not raw_key:
		return None, False
	scrubbed = frappe.scrub(raw_key)
	if scrubbed and scrubbed in store:
		return store[scrubbed], True
	if raw_key in store and raw_key != scrubbed:
		return store[raw_key], True
	return None, False


def _preview_defaults_for_block(
	block_doc,
	base_context: Dict[str, Any] | None = None,
	template_doc=None,
) -> Dict[str, Any]:
	"""Collect per-block preview defaults keyed by variable name.

	Spiegelt die Datenquellen aus ``_apply_block_variables`` (Durchlauf-Render):

	1. ``template_doc.inline_baustein_werte[block][var]`` — vom Editor pro Vorlage
	   gepflegte Text-/Bool-Werte (höchste Priorität für Text-Variablen).
	2. ``template_doc.inline_baustein_pfade[block][var]`` — vom Editor pro Vorlage
	   gepflegte Doctype-Pfade (höchste Priorität für Path-Resolution).
	3. ``block_doc.standardpfade[iteration_doctype]`` — Default-Pfade des Bausteins.
	4. ``row.preview_default`` — Text-Fallback aus der Variablen-Row.
	5. ``optional``-Flag → leerer String, wenn nichts gefunden.

	So produziert der Split-Preview dieselben Werte wie der echte Durchlauf-Render
	(ein-Pipeline-Verhalten für Baustein-Variablen).
	"""
	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		_get_block_default_path_map,
		_resolve_value_path,
	)

	defaults: Dict[str, Any] = {}

	# Vorlagen-spezifische Overrides aus inline_baustein_werte / _pfade lesen.
	inline_values: Dict[str, Any] = {}
	inline_pfade: Dict[str, str] = {}
	if template_doc is not None:
		try:
			werte_root = frappe.parse_json(template_doc.get("inline_baustein_werte") or "{}")
			if isinstance(werte_root, dict):
				per_block = werte_root.get(block_doc.name) or {}
				if isinstance(per_block, dict):
					inline_values = per_block
		except Exception:
			inline_values = {}
		try:
			pfade_root = frappe.parse_json(template_doc.get("inline_baustein_pfade") or "{}")
			if isinstance(pfade_root, dict):
				per_block_p = pfade_root.get(block_doc.name) or {}
				if isinstance(per_block_p, dict):
					inline_pfade = per_block_p
		except Exception:
			inline_pfade = {}

	target_doctype = cstr(getattr(template_doc, "haupt_verteil_objekt", "") or "").strip()
	if not target_doctype and base_context is not None:
		target_doctype = cstr(getattr(base_context.get("objekt"), "doctype", "") or "").strip()
	path_map = _get_block_default_path_map(block_doc, target_doctype) if target_doctype else {}

	for row in block_doc.get("variables") or []:
		varname = cstr(getattr(row, "variable", "") or "").strip()
		if not varname:
			continue
		variable_type = cstr(getattr(row, "variable_type", None) or "").strip() or "Text"
		is_text_like = variable_type in ("Text", "Bool")
		is_optional = bool(int(getattr(row, "optional", 0) or 0))

		# 1) Inline-Werte-Override (vom Editor gepflegt) — Priorität für Text/Bool.
		inline_val, inline_found = _lookup_inline_key(inline_values, varname)
		if inline_found:
			defaults[varname] = inline_val
			continue

		# 2) Path-Resolution für Doctype-Variablen.
		if not is_text_like and base_context is not None:
			inline_pf_val, _ = _lookup_inline_key(inline_pfade, varname)
			pm_val, _ = _lookup_inline_key(path_map, varname)
			pm_ref_val, _ = _lookup_inline_key(path_map, getattr(row, "reference_doctype", None))
			path = (
				cstr(inline_pf_val or "").strip()
				or cstr(pm_val or "").strip()
				or cstr(pm_ref_val or "").strip()
				or "__self__"
			)
			try:
				value = _resolve_value_path(path, base_context)
			except Exception:
				value = None
			if value is not None:
				defaults[varname] = value
				continue

		# 3) preview_default als Text-Fallback.
		preview = cstr(getattr(row, "preview_default", "") or "").strip()
		if preview:
			defaults[varname] = preview
			continue

		# 4) Optional-Flag: leerer String, sonst undefined → Jinja-Fehler.
		if is_optional:
			defaults[varname] = ""

	return defaults


def _preview_defaults_for_template(
	template_doc,
	base_context: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
	"""Collect Vorlage-Level-Variable defaults für den Split-Preview.

	Spiegelt die Datenquellen aus
	``serienbrief_durchlauf._apply_template_variables`` (Durchlauf-Render):

	1. ``template_doc.variablen_werte[var]`` — vom Editor gesetzter Festwert
	   bzw. Pfad pro Vorlage (höchste Priorität).
	2. ``template_doc.pfad_zuordnung[var]`` — fallback-Pfad für Doctype-
	   Variablen, wenn kein expliziter Festwert/Pfad in ``variablen_werte``.
	3. ``optional``-Flag → leerer String, wenn nichts gefunden.

	So produziert der Split-Preview dieselben Werte wie der echte Durchlauf-
	Render (ein-Pipeline-Verhalten für Vorlage-Variablen, analog zur Block-
	Variant in ``_preview_defaults_for_block``).
	"""
	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		RECORD_TYPES,
		_load_record_value,
		_parse_mapping,
		_parse_variable_values,
		_resolve_value_path,
	)

	defaults: Dict[str, Any] = {}

	variable_defs = template_doc.get("variables") or []
	if not variable_defs:
		return defaults

	mapping = _parse_variable_values(template_doc.get("variablen_werte"))
	path_mapping = _parse_mapping(template_doc.get("pfad_zuordnung"))

	for row in variable_defs:
		varname = cstr(getattr(row, "variable", "") or "").strip()
		if not varname:
			continue
		key = frappe.scrub(varname)
		variable_type = cstr(getattr(row, "variable_type", None) or "").strip() or "Text"
		is_text_like = variable_type in {"String", "Zahl", "Bool", "Datum", "Text"}
		is_optional = bool(int(getattr(row, "optional", 0) or 0))

		entry = mapping.get(key) or {}
		path = cstr(entry.get("path") or "").strip()
		value = entry.get("value")

		if variable_type in RECORD_TYPES and value not in (None, ""):
			# Fest gewählter Datensatz wie im Durchlauf; Fehler (fehlt, kein Recht)
			# zeigt die Vorschau wie unauflösbare Pfade als fehlenden Wert.
			try:
				record = _load_record_value(value, getattr(row, "reference_doctype", None), variable_type, varname)
			except Exception:
				record = None
			if record is not None:
				defaults[key] = record
				continue
			# Den Datensatz-Namen nie als Text einsetzen.
			value = None

		# Doctype-Variablen: ggf. Fallback-Pfad aus pfad_zuordnung.
		if not is_text_like and not path:
			path = (
				cstr(path_mapping.get(key) or "").strip()
				or cstr(path_mapping.get(varname) or "").strip()
				or cstr(path_mapping.get(getattr(row, "reference_doctype", None)) or "").strip()
			)

		resolved = None
		if path and base_context is not None:
			try:
				resolved = _resolve_value_path(path, base_context)
			except Exception:
				resolved = None
		# Bewusst gesetzter Leer-String ist gültiger Wert; nur echtes ``None`` zählt als fehlend.
		if resolved is None and value is not None:
			resolved = value

		if resolved is not None:
			defaults[key] = resolved
			continue

		if is_optional:
			defaults[key] = ""

	return defaults


def _wrap_with_serienbrief_dokument_print_format(body_html: str, template_doc=None) -> str:
	"""Wrap preview HTML with the Serienbrief Dokument print format so the split preview
	matches the rendering users will see in the generated PDF.

	Wenn ``template_doc`` übergeben wird, fließt ihr Name als ``doc.vorlage`` in das
	tmp_doc — sonst rendert der Print-Format-Footer leer (das Footer-Jinja prüft
	``doc.vorlage and frappe.db.exists("Serienbrief Vorlage", ...)``).
	"""
	try:
		pf_html = frappe.db.get_value("Print Format", "Serienbrief Dokument", "html") or ""
	except Exception:
		pf_html = ""

	# Muss zum echten PDF-Render-Pfad passen: dort wird der Body in
	# ``<div class="serienbrief-page">`` gehüllt, weil die Print-Format-CSS
	# margins/line-height nur an ``.serienbrief-page p`` bindet (siehe install.py
	# und serienbrief_durchlauf._render_segments_pdf_bytes). Ohne diesen Wrapper
	# erbt die Preview Browser-Default-<p>-Margins und sieht weiter gespreizt
	# aus als das gerenderte PDF.
	page_wrapped = f'<div class="serienbrief-page">{body_html}</div>'

	preview_styles = """
		.hv-preview-field {
			background: #fff2a8;
			border-radius: 2px;
			padding: 0 2px;
		}
	"""

	if not pf_html:
		return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><style>{preview_styles}</style></head>
<body><div class="print-format">{page_wrapped}</div></body>
</html>"""

	vorlage_name = cstr(getattr(template_doc, "name", "") or "").strip() if template_doc else ""
	tmp_doc = frappe._dict({
		"docstatus": 0,
		"html": page_wrapped,
		"name": "VORSCHAU",
		"vorlage": vorlage_name or None,
	})
	try:
		rendered_pf = frappe.render_template(pf_html, {"doc": tmp_doc})
	except Exception:
		rendered_pf = page_wrapped

	return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>{preview_styles}</style>
</head>
<body>
<div class="print-format">
{rendered_pf}
</div>
</body>
</html>"""


def _split_preview_finalize_value(value) -> Markup | str:
	# Frappe's jenv has autoescape=False, so macros return plain ``str`` (Markup
	# stringifies on concatenation). Escaping here would turn HTML produced
	# inside expressions — macros, ``{{ sep | safe }}`` separators, manually
	# joined ``<br/>`` address strings — into literal ``&lt;br/&gt;`` in the
	# preview. Leaving the value raw mirrors the real render flow.
	if value is None:
		# Konsistent zum Durchlauf-finalize: ``None`` ist kein gültiger Render-
		# Output (sonst würde wörtlich „None" im PDF stehen). Wirft einen
		# UndefinedError, der die Live-Preview als Status-Meldung anzeigt.
		from jinja2 import UndefinedError

		raise UndefinedError("Wert ist None")
	if isinstance(value, SplitPreviewUndefined):
		value = str(value)
	if isinstance(value, Markup):
		return Markup(f'<span class="hv-preview-field">{value}</span>')
	text = cstr(value)
	if not text:
		return ""
	return Markup(f'<span class="hv-preview-field">{text}</span>')


def _load_template_doc(template: str | None = None, template_doc: Dict[str, Any] | None = None):
	if isinstance(template_doc, str):
		try:
			template_doc = json.loads(template_doc)
		except Exception:
			template_doc = None

	if template_doc:
		if not isinstance(template_doc, dict) or template_doc.get("doctype") != "Serienbrief Vorlage":
			frappe.throw(
				_("Ungültiger Dokumenttyp für die Serienbrief-Vorschau."),
				frappe.ValidationError,
			)
		return frappe.get_doc(template_doc)
	if template:
		return frappe.get_doc("Serienbrief Vorlage", template)

	frappe.throw(_("Bitte wählen Sie eine Vorlage."))


def _require_template_preview_permission(doc, *, supplied_template_doc: bool) -> None:
	"""Authorize stored previews and the more powerful in-memory editor preview."""
	template_name = cstr(getattr(doc, "name", None) or "").strip()
	if supplied_template_doc:
		if template_name and frappe.db.exists("Serienbrief Vorlage", template_name):
			permission_type = "write"
			message = _("Keine Berechtigung, diese Vorlage zu bearbeiten.")
		else:
			permission_type = "create"
			message = _("Keine Berechtigung, eine Vorlage anzulegen.")
	else:
		permission_type = "read"
		message = _("Keine Berechtigung, diese Vorlage zu lesen.")

	if not frappe.has_permission(
		"Serienbrief Vorlage",
		permission_type,
		doc=template_name if template_name and permission_type != "create" else None,
	):
		frappe.throw(message, frappe.PermissionError)


def _build_raw_template_html(template_doc) -> str:
	standard_text = _get_template_template_source(template_doc).strip()
	content_position = cstr(getattr(template_doc, "content_position", "")).strip() or "Nach Bausteinen"
	inline_mode = bool(standard_text and ("baustein(" in standard_text or "textbaustein(" in standard_text))

	def is_footer_block(block_doc) -> bool:
		return cstr(getattr(block_doc, "render_position", None) or "Body").strip() == "Footer"

	def render_raw_block(block_name: str) -> str:
		name = cstr(block_name).strip()
		if not name:
			return ""

		try:
			block_doc = get_textbaustein(name, template=template_doc)
		except frappe.DoesNotExistError:
			return ""
		if is_footer_block(block_doc):
			return ""

		template_source = _get_block_template_source(block_doc).strip()
		if not template_source:
			return ""

		return f'<div class="serienbrief-block" data-block="{cstr(block_doc.name)}">{template_source}</div>'

	def replace_inline_blocks(text: str) -> str:
		if not text:
			return ""
		pattern = r"\{\{\s*(?:baustein|textbaustein)\(\s*['\\\"]([^'\\\"]+)['\\\"]\s*\)\s*\}\}"
		return re.sub(pattern, lambda m: render_raw_block(m.group(1)), text)

	standard_body = replace_inline_blocks(standard_text) if inline_mode else standard_text
	standard_html = (
		f'<div class="serienbrief-block serienbrief-content" data-block="standardtext">{standard_body}</div>'
		if standard_body
		else ""
	)

	if inline_mode:
		if not standard_html:
			return ""
		return _wrap_preview_html(standard_html, template_doc=template_doc)

	blocks: list[str] = []

	for row in template_doc.get("textbausteine") or []:
		block_name = getattr(row, "baustein", None)
		if not block_name:
			continue

		try:
			block_doc = get_textbaustein(block_name, template=template_doc)
		except frappe.DoesNotExistError:
			continue

		rendered = render_raw_block(cstr(block_doc.name))
		if rendered:
			blocks.append(rendered)

	html_blocks: list[str] = []
	if content_position == "Vor Bausteinen":
		if standard_html:
			html_blocks.append(standard_html)
		html_blocks.extend(blocks)
	else:
		html_blocks.extend(blocks)
		if standard_html:
			html_blocks.append(standard_html)

	if not html_blocks:
		return ""

	return _wrap_preview_html("\n".join(html_blocks), template_doc=template_doc)


def _build_split_preview_html(template_doc, druck_schwarz_weiss: bool = False, diagnostics=None, placeholder_fields=None) -> str:
	"""Rendert Beispielwerte durch denselben Segmentpfad wie einen echten Durchlauf.

	Nur das Iterationsobjekt, Frappe-Zugriffe und fehlende Eingabewerte sind
	Mocks. Baustein-Reihenfolge, Variablenauflösung, ``outputs`` und Jinja laufen
	über ``SerienbriefDurchlauf._render_template_content``.
	"""
	from frappe.utils import today

	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		_build_value_override_mapping,
	)

	durchlauf = frappe.new_doc("Serienbrief Durchlauf")
	durchlauf.title = f"Vorschau: {template_doc.title or template_doc.name}"
	durchlauf.vorlage = template_doc.name
	durchlauf.date = today()
	durchlauf._druck_schwarz_weiss = bool(druck_schwarz_weiss)
	durchlauf.iteration_doctype = cstr(
		getattr(template_doc, "haupt_verteil_objekt", None) or ""
	).strip()

	# Ungespeicherte Editor-Zuordnungen müssen wie bei der echten Live-Vorschau
	# aus dem in-memory Template kommen, nicht aus dem Dokument-Cache.
	inline_pfade = frappe.parse_json(template_doc.get("inline_baustein_pfade") or "{}")
	durchlauf._inline_bp_cache = inline_pfade if isinstance(inline_pfade, dict) else {}
	inline_werte = frappe.parse_json(template_doc.get("inline_baustein_werte") or "{}")
	durchlauf._inline_bv_cache = inline_werte if isinstance(inline_werte, dict) else {}

	context = _split_preview_context(
		druck_schwarz_weiss=druck_schwarz_weiss,
		template_doc=template_doc,
	)
	context["_serienbrief_value_overrides"] = _build_value_override_mapping(
		template_doc,
		durchlauf,
	)

	try:
		# Zuerst die produktive Auflösung; Mock-Defaults füllen ausschließlich
		# danach noch offene Variablen.
		durchlauf._apply_template_variables(context, template_doc)
		for key, value in _preview_defaults_for_template(
			template_doc,
			base_context=context,
		).items():
			if key not in context or context.get(key) is None:
				context[key] = value
		from mail_merge.mail_merge.utils.preview_diagnostics import require_preview_inputs

		if placeholder_fields is not None:
			from mail_merge.mail_merge.utils.preview_placeholders import fill_preview_placeholders

			placeholder_fields.extend(fill_preview_placeholders(template_doc, context))
		require_preview_inputs(template_doc, context)

		block_names: list[str] = []
		for match in re.finditer(
			r"\{\{\s*(?:baustein|textbaustein)\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}",
			_get_template_template_source(template_doc),
		):
			name = cstr(match.group(1)).strip()
			if name and name not in block_names:
				block_names.append(name)
		for row in template_doc.get("textbausteine") or []:
			name = cstr(getattr(row, "baustein", None) or "").strip()
			if name and name not in block_names:
				block_names.append(name)

		preview_block_defaults: dict[str, dict[str, Any]] = {}
		for name in block_names:
			try:
				block_doc = get_textbaustein(name, template=template_doc)
			except frappe.DoesNotExistError:
				continue
			preview_block_defaults[name] = _preview_defaults_for_block(
				block_doc,
				base_context=context,
				template_doc=template_doc,
			)
		durchlauf._preview_block_defaults = preview_block_defaults

		segments = durchlauf._render_template_content(template_doc, context)
		if not segments:
			return ""
		return durchlauf._render_segments_preview_html(segments)
	except Exception as exc:
		if diagnostics is not None:
			from mail_merge.mail_merge.utils.preview_diagnostics import preview_error

			diagnostics.append(preview_error(exc, template_doc))
			return ""
		# Legacy HTML-only consumers retain an inline error marker. PDF
		# previews use the structured diagnostics branch above instead.
		return (
			'<div class="serienbrief-block serienbrief-content" data-block="standardtext">'
			f"{_split_preview_error_marker(exc)}</div>"
		)


def _preview_pdf_options() -> Dict[str, str]:
	# EINE gemeinsame Quelle mit dem Versand, damit Vorschau und finales PDF nie wieder
	# unterschiedliche Ränder/Page-Breaks haben. Werte stammen aus ``Serienbrief
	# Einstellungen`` (Single) — siehe ``get_serienbrief_pdf_options``.
	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		get_serienbrief_pdf_options,
	)

	return get_serienbrief_pdf_options()


def _render_through_serienbrief_dokument_print_format(
	body_html: str,
	template_doc,
	docstatus: int = 0,
	*,
	iteration_doctype: str | None = None,
	iteration_name: str | None = None,
	is_mock: bool = False,
) -> bytes:
	"""Wickelt einen vorgerenderten HTML-Body durch genau dieselbe Print-Format-
	Pipeline, die der Serienbrief Durchlauf für das finale PDF nutzt:
	``frappe.get_print("Serienbrief Dokument", doc=ephemeral, as_pdf=True,
	pdf_options=...)``. Damit kommen Page-Footer (mit Frappe-Footer-Patch),
	DRAFT-Watermark, ``@page``-Margins und CSS aus derselben Quelle wie im
	echten Durchlauf — Preview ist pixelgleich (außer PDF-Form-Bausteinen,
	siehe ``_render_segments_via_durchlauf``).

	``iteration_doctype`` / ``iteration_name``: optional, werden am ephemeren
	Doc gesetzt, damit der Footer-Helper das Iterationsobjekt resolven kann.
	``is_mock``: True für Live-Preview mit SplitPreview-Mocks — setzt das
	``hv_serienbrief_split_preview``-Flag, sodass der Footer-Helper ein
	Mock-Snippet rendert statt echten Resolver gegen Mocks zu jagen.
	"""
	page_wrapped = f'<div class="serienbrief-page">{body_html}</div>'
	# ``serienbrief-root`` setzt das Print-Format-CSS — Klasse muss vorhanden
	# sein, sonst greift die Schrift-/Margin-Regel aus install.py nicht.
	fragment = f'<div class="serienbrief-root">{page_wrapped}</div>'

	ephemeral = frappe.new_doc("Serienbrief Dokument")
	# Frappe requires a filename even for an unsaved print preview.
	ephemeral.name = "Serienbrief-Vorschau"
	ephemeral.html = fragment
	ephemeral.vorlage = template_doc.name if template_doc else None
	ephemeral.docstatus = int(docstatus or 0)
	if iteration_doctype:
		ephemeral.iteration_doctype = iteration_doctype
	if iteration_name:
		ephemeral.objekt = iteration_name

	previous_flag = frappe.flags.get("hv_serienbrief_split_preview")
	if is_mock:
		frappe.flags.hv_serienbrief_split_preview = True
	try:
		pdf_bytes = frappe.get_print(
			"Serienbrief Dokument",
			None,
			print_format="Serienbrief Dokument",
			as_pdf=True,
			doc=ephemeral,
			pdf_options=_preview_pdf_options(),
		)
		# Seitenzahlen-Overlay nur bei mehrseitigen PDFs (Single-Page bleibt sauber).
		# Chrome's @page-margin-Boxes funktionieren nicht zusammen mit Frappes Footer-
		# Stamp; daher post-processing hier statt CSS.
		from mail_merge.mail_merge.utils.pdf_page_numbers import (
			add_page_numbers_if_multipage,
		)
		return add_page_numbers_if_multipage(pdf_bytes)
	finally:
		if is_mock:
			frappe.flags.hv_serienbrief_split_preview = previous_flag


def _render_segments_via_durchlauf(
	template_doc,
	iteration_doctype: str,
	iteration_name: str,
	druck_schwarz_weiss: bool = False,
	placeholder_fields=None,
) -> str:
	"""Baut für genau ein Zielobjekt den HTML-Body über den echten
	SerienbriefDurchlauf-Render-Pfad: ``_get_iteration_rows`` → ``_build_context``
	→ ``_render_template_content`` → ``_render_segments_preview_html``. Das
	Resultat ist ein HTML-Fragment, das anschließend durch
	``_render_through_serienbrief_dokument_print_format`` zum finalen PDF wird.

	Caveat: PDF-Form-Bausteine landen in der Preview als gestrichelter
	``serienbrief-pdf-placeholder``, nicht als echte PDF-Pages — der Final-Pfad
	merged dort echte PDF-Bytes via ``_render_dokument_hybrid_print_pdf``, was
	einen persistierten ``Serienbrief Dokument`` mit ``generated_pdf_file``
	voraussetzt. Für die Live-Preview ist der Platzhalter ausreichend.
	"""
	from frappe.utils import today

	from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
		_collect_template_requirements,
	)

	if not frappe.db.exists(iteration_doctype, iteration_name):
		frappe.throw(
			_("Iterationsobjekt {0} {1} existiert nicht.").format(iteration_doctype, iteration_name)
		)
	if not frappe.has_permission(iteration_doctype, "read", doc=iteration_name):
		frappe.throw(
			_("Keine Berechtigung, das ausgewählte Vorschauobjekt zu lesen."),
			frappe.PermissionError,
		)

	durchlauf = frappe.new_doc("Serienbrief Durchlauf")
	durchlauf.title = f"Vorschau: {template_doc.title or template_doc.name}"
	durchlauf.vorlage = template_doc.name
	durchlauf.date = today()
	durchlauf._druck_schwarz_weiss = bool(druck_schwarz_weiss)
	durchlauf.iteration_doctype = iteration_doctype
	durchlauf.append(
		"iteration_objekte",
		{"iteration_doctype": iteration_doctype, "objekt": iteration_name},
	)
	# Live-Preview: die (ggf. ungespeicherten) inline-Baustein-Pfad-Overrides aus dem
	# in-memory Vorlagen-Doc verwenden. Sonst würde _get_inline_baustein_pfade() sie per
	# get_cached_doc aus der DB nachladen und den Editor-Stand ignorieren. Den Cache-Slot
	# direkt vorbelegen (kurzschließt den DB-Read).
	inline_override = frappe.parse_json(template_doc.get("inline_baustein_pfade") or "{}")
	durchlauf._inline_bp_cache = inline_override if isinstance(inline_override, dict) else {}
	# Parallel dazu: Text-/Bool-Werte pro inline-Baustein (selbes Schema, separates Feld).
	inline_werte = frappe.parse_json(template_doc.get("inline_baustein_werte") or "{}")
	durchlauf._inline_bv_cache = inline_werte if isinstance(inline_werte, dict) else {}

	rows = durchlauf._get_iteration_rows()
	if not rows:
		frappe.throw(_("Zielobjekt konnte nicht aus {0} ermittelt werden.").format(iteration_name))

	requirements = _collect_template_requirements(template_doc, iteration_doctype)

	# Resolve first without an early generic missing-variable exception.
	# The preflight below reports all open declared inputs together.
	context = durchlauf._build_context(
		rows[0],
		index=1,
		requirements=requirements,
		template=template_doc,
		total=1,
		strict_variables=False,
	)
	from mail_merge.mail_merge.utils.preview_diagnostics import require_preview_inputs

	if placeholder_fields is not None:
		from mail_merge.mail_merge.utils.preview_placeholders import fill_preview_placeholders

		placeholder_fields.extend(fill_preview_placeholders(template_doc, context))
	require_preview_inputs(template_doc, context)

	segments = durchlauf._render_template_content(template_doc, context)
	if not segments:
		frappe.throw(_("Vorlage produzierte kein Render-Output."))

	return durchlauf._render_segments_preview_html(segments)


@frappe.whitelist()
def render_template_preview_pdf(
	template: str | None = None,
	template_doc: Dict[str, Any] | None = None,
	split_preview: bool | None = None,
	iteration_doctype: str | None = None,
	iteration_objekt: str | None = None,
	druck_schwarz_weiss: int | str = 0,
	_skip_cache: bool = False,
	placeholder_mode: int | str = 0,
) -> Dict[str, Any]:
	doc = _load_template_doc(template, template_doc)
	_require_template_preview_permission(
		doc,
		supplied_template_doc=bool(template_doc),
	)
	druck_sw = bool(cint(druck_schwarz_weiss or 0))

	iter_dt = (
		cstr(iteration_doctype or "").strip()
		or cstr(getattr(doc, "haupt_verteil_objekt", "") or "").strip()
	)
	iter_name = cstr(iteration_objekt or "").strip()
	from mail_merge.mail_merge.utils.preview_diagnostics import preview_error, preview_inputs

	inputs = preview_inputs(doc)
	from mail_merge.mail_merge.utils.preview_placeholders import placeholder_notice

	use_placeholders = bool(cint(placeholder_mode))
	if use_placeholders and not iter_name:
		split_preview = True
	placeholder_fields = [] if use_placeholders else None
	preview_meta = {"placeholder_mode": use_placeholders, "placeholders": placeholder_fields or [],
		"warnings": [placeholder_notice()] if use_placeholders else []}
	errors = []
	mode = "durchlauf" if iter_dt and iter_name else "split_preview" if split_preview else "raw"
	if mode == "durchlauf":
		try:
			body = _render_segments_via_durchlauf(doc, iter_dt, iter_name, druck_schwarz_weiss=druck_sw, placeholder_fields=placeholder_fields)
		except frappe.PermissionError:
			raise
		except Exception as exc:
			errors.append(preview_error(exc, doc))
	elif mode == "split_preview":
		body = _build_split_preview_html(doc, druck_schwarz_weiss=druck_sw, diagnostics=errors, placeholder_fields=placeholder_fields)
	preview_meta["placeholders"] = placeholder_fields or []
	if errors:
		return {**preview_meta, "ready": False, "pdf_base64": "", "mode": mode, "inputs": inputs, "errors": errors}
	if mode != "raw" and not body:
		return {**preview_meta, "ready": False, "pdf_base64": "", "mode": mode, "inputs": inputs,
			"errors": [{"code": "EMPTY_DOCUMENT", "message": "Die Vorlage liefert keinen Briefinhalt.", "action": "review_template", "issues": []}]}

	# Validate inputs and render source before trusting a cached PDF: older
	# caches can contain a PDF of an error marker rather than a letter.
	# Cache-Hit-Pfad: gespeicherte Vorlage + Split-Preview-Modus (kein konkreter
	# Zielobjekt) + vorhandenes preview_pdf_file → File direkt zurückgeben, kein
	# Live-Render. Invalidiert nur beim on_update der Vorlage (siehe
	# enqueue_preview_regeneration). Live-Render bleibt im Editor-Pfad
	# und für echte Zielobjekte (iter_dt + iter_name).
	# ``_skip_cache`` ist der Re-Entry-Schutz für regenerate_preview_pdf selbst,
	# damit der Cache nicht aus sich selbst entsteht.
	# ``cint(split_preview)`` ist hier essenziell: ohne den Check würde ein
	# Aufruf im Raw-Modus (split_preview=None/False) fälschlicherweise das
	# Split-Preview-PDF (mit gelben Beispielwert-Highlights) ausliefern.
	if not use_placeholders and not druck_sw and not _skip_cache and not iter_name and template and not template_doc and cint(split_preview):
		cached_file = cstr(getattr(doc, "preview_pdf_file", "") or "").strip()
		if cached_file:
			try:
				pdf_bytes = read_file_url_bytes(cached_file)
			except Exception:
				# File evtl. weg / Permission-Fehler → live rendern als Fallback.
				pdf_bytes = None
			if pdf_bytes:
				return {
					**preview_meta,
					"ready": True, "inputs": inputs, "errors": [],
					"pdf_base64": base64.b64encode(pdf_bytes).decode("utf-8"),
					"filename": f"vorlage-preview-{frappe.scrub(doc.name or doc.title or 'vorlage')}.pdf",
					"mode": "cached",
				}

	# Modus A: 1:1-Render mit echtem Zielobjekt über den Durchlauf-Pfad.
	# Modus B: Split-Preview mit Beispielwerten, aber durch dieselbe Print-
	# Format-Pipeline gewickelt (Footer/Watermark/Margins identisch).
	if iter_dt and iter_name:
		mode = "durchlauf"
	elif split_preview:
		mode = "split_preview"
		# Gelbe Hervorhebung der Beispielwerte (passt zur Optik im Quill-
		# Editor, siehe ``_split_preview_finalize_value``). Wird nur in
		# Modus B injiziert — Modus A rendert echte Daten ohne Markup.
		# Rote Markierung für Vorlagenfehler (``_split_preview_error_marker``),
		# damit kaputte Tokens/Bausteine sichtbar sind statt die Vorschau zu 500en.
		if body:
			body = (
				'<style>.hv-preview-field{background:#fff2a8;'
				'border-radius:2px;padding:0 2px;}'
				'.hv-preview-error{background:#fde2e1;color:#b42318;'
				'border-radius:2px;padding:0 3px;font-size:0.9em;}'
				'</style>' + body
			)
	else:
		body = _build_raw_template_html(doc)
		if not body:
			frappe.throw(_("Die Vorlage enthält keinen Inhalt."))
		# Raw-Modus bleibt der alte CSS-Wrap (kein Print-Format) — wird über
		# den ``Vorlage drucken``-Button aufgerufen, nicht im Live-Preview.
		try:
			pdf_bytes = get_pdf(body)
		except Exception as exc:
			return {**preview_meta, "ready": False, "pdf_base64": "", "mode": "raw", "inputs": inputs, "errors": [preview_error(exc, doc, phase="pdf")]}
		filename = f"vorlage-preview-{frappe.scrub(doc.name or doc.title or 'vorlage')}.pdf"
		return {
			**preview_meta,
			"ready": True, "inputs": inputs, "errors": [],
			"pdf_base64": base64.b64encode(pdf_bytes).decode("utf-8"),
			"filename": filename,
			"mode": "raw",
		}

	if not body:
		frappe.throw(_("Die Vorlage enthält keinen Inhalt."))

	if use_placeholders:
		body = ('<div style="position:fixed;top:0;right:0;z-index:100;'
			'font-size:8pt;color:#755013;background:#fff3d7;padding:2px 6px;">'
			'Layoutvorschau · Platzhalter · keine Prüfung mit echten Eingaben</div>' + body)

	# docstatus=1 → kein DRAFT-Watermark im Preview. Doc ist ephemer, wird
	# nie gespeichert; das ist nur für die Print-Pipeline-Wahrnehmung.
	# is_mock=True nur im Split-Preview-Modus; im Durchlauf-Modus läuft der
	# Footer-Helper mit echten Iterationsobjekt-Daten.
	try:
		pdf_bytes = _render_through_serienbrief_dokument_print_format(
			body, doc, docstatus=1,
			iteration_doctype=iter_dt if mode == "durchlauf" else None,
			iteration_name=iter_name if mode == "durchlauf" else None,
			is_mock=(mode == "split_preview"),
		)
	except Exception as exc:
		return {**preview_meta, "ready": False, "pdf_base64": "", "mode": mode, "inputs": inputs, "errors": [preview_error(exc, doc, phase="pdf")]}
	filename = f"vorlage-preview-{frappe.scrub(doc.name or doc.title or 'vorlage')}.pdf"
	return {
		**preview_meta,
		"ready": True, "inputs": inputs, "errors": [],
		"pdf_base64": base64.b64encode(pdf_bytes).decode("utf-8"),
		"filename": filename,
		"mode": mode,
	}


@frappe.whitelist()
def render_editor_preview_pdf(
	template: str | None = None,
	html: str | None = None,
	variables: str | None = None,
	baustein_pfade: str | None = None,
	baustein_werte: str | None = None,
	baustein_keys: str | None = None,
	iteration_doctype: str | None = None,
	iteration_objekt: str | None = None,
	split_preview: bool | None = None,
	preview_values: str | None = None,
	druck_schwarz_weiss: int | str = 0,
	placeholder_mode: int | str = 0,
) -> Dict[str, Any]:
	"""Live-Vorschau für den Editor: lädt die gespeicherte Vorlage, überschreibt Content/
	Variablen/Baustein-Pfade **in-memory** (ohne zu speichern) mit dem aktuellen Editor-Stand
	und rendert. So zeigt die Vorschau ungespeicherte Edits.

	``preview_values`` (JSON ``{key: wert}``) sind transiente Werte für Text-Variablen,
	die der Autor sonst erst beim Durchlauf pro Lauf eingibt (Eingabe-Variablen). Sie werden
	**nur** auf das ephemere Vorschau-Doc gemergt und nie gespeichert — sie verändern also
	weder die Variablen-Definition noch den gespeicherten Default."""
	template_name = (template or "").strip()
	if not template_name:
		frappe.throw(_("Bitte eine Vorlage angeben."))
	if not frappe.has_permission("Serienbrief Vorlage", "write", doc=template_name):
		frappe.throw(_("Keine Berechtigung, diese Vorlage zu bearbeiten."), frappe.PermissionError)

	doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	if html is not None:
		if doc.content_type == "HTML + Jinja":
			doc.html_content = cstr(html)
		else:
			doc.content = cstr(html)
	if variables is not None:
		_apply_editor_variables(doc, variables)
	if baustein_keys is not None:
		_apply_editor_baustein_keys(doc, html if html is not None else _get_template_template_source(doc), baustein_keys)
	if baustein_pfade is not None:
		parsed = _parse_path_mapping(baustein_pfade)
		doc.inline_baustein_pfade = frappe.as_json(parsed) if parsed else ""
	if baustein_werte is not None:
		parsed_w = _parse_path_mapping(baustein_werte)
		doc.inline_baustein_werte = frappe.as_json(parsed_w) if parsed_w else ""
	# Transiente Vorschau-Werte über die (aus den Definitionen gebauten) Defaults legen.
	from mail_merge.mail_merge.utils.preview_diagnostics import PreviewInputError, apply_preview_values, preview_error, preview_inputs

	try:
		apply_preview_values(doc, preview_values)
	except PreviewInputError as exc:
		return {"ready": False, "pdf_base64": "", "mode": "input", "inputs": preview_inputs(doc), "errors": [preview_error(exc, doc)]}

	return render_template_preview_pdf(
		template_doc=doc.as_dict(),
		iteration_doctype=iteration_doctype,
		iteration_objekt=iteration_objekt,
		split_preview=split_preview,
		druck_schwarz_weiss=druck_schwarz_weiss,
		placeholder_mode=placeholder_mode,
	)


@frappe.whitelist()
def render_editor_baustein_previews(
	template: str | None = None,
	html: str | None = None,
	variables: str | None = None,
	baustein_pfade: str | None = None,
	baustein_werte: str | None = None,
	baustein_keys: str | None = None,
	iteration_doctype: str | None = None,
	iteration_objekt: str | None = None,
	preview_values: str | None = None,
) -> Dict[str, Any]:
	"""Rendert die im Editor sichtbaren Inline-Bausteine als HTML-Snippets.

	Der Editor speichert weiterhin nur ``{{ baustein("…") }}``, kann im
	Layoutmodus aber an derselben Stelle den gerenderten Beispiel-Inhalt zeigen.
	Die Werte-/Pfadlogik ist absichtlich dieselbe wie in der Split-PDF-Vorschau,
	nur ohne PDF-Erzeugung.
	"""
	template_name = (template or "").strip()
	if not template_name:
		frappe.throw(_("Bitte eine Vorlage angeben."))
	if not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu lesen."), frappe.PermissionError)

	doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	if html is not None:
		if doc.content_type == "HTML + Jinja":
			doc.html_content = cstr(html)
		else:
			doc.content = cstr(html)
	if variables is not None:
		_apply_editor_variables(doc, variables)
	if baustein_keys is not None:
		_apply_editor_baustein_keys(doc, html if html is not None else _get_template_template_source(doc), baustein_keys)
	if baustein_pfade is not None:
		parsed = _parse_path_mapping(baustein_pfade)
		doc.inline_baustein_pfade = frappe.as_json(parsed) if parsed else ""
	if baustein_werte is not None:
		parsed_w = _parse_path_mapping(baustein_werte)
		doc.inline_baustein_werte = frappe.as_json(parsed_w) if parsed_w else ""
	if preview_values is not None:
		pv = frappe.parse_json(preview_values)
		if isinstance(pv, dict) and pv:
			werte = frappe.parse_json(doc.variablen_werte) if doc.variablen_werte else {}
			if not isinstance(werte, dict):
				werte = {}
			for raw_key, val in pv.items():
				key = frappe.scrub(cstr(raw_key))
				if key and val not in (None, ""):
					werte[key] = {"value": val}
			doc.variablen_werte = frappe.as_json(werte) if werte else ""

	source = cstr(html if html is not None else _get_template_template_source(doc))
	names: list[str] = []
	for match in re.finditer(
		r"\{\{\s*(?:baustein|textbaustein)\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}",
		source,
	):
		name = cstr(match.group(1)).strip()
		if name and name not in names:
			names.append(name)
	placeholder_tokens: list[str] = []
	for match in re.finditer(r"\{\{[\s\S]*?\}\}", source):
		token = cstr(match.group(0))
		if re.match(r"\{\{\s*(?:baustein|textbaustein)\(", token):
			continue
		if token not in placeholder_tokens:
			placeholder_tokens.append(token)

	template_defaults = _preview_defaults_for_template(
		doc,
		base_context=_split_preview_context(template_doc=doc),
	)
	previews: Dict[str, str] = {}
	iter_dt = cstr(iteration_doctype or "").strip()
	iter_name = cstr(iteration_objekt or "").strip()

	real_context: Dict[str, Any] | None = None
	durchlauf = None
	if iter_dt and iter_name and frappe.db.exists(iter_dt, iter_name):
		from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
			_collect_template_requirements,
		)

		durchlauf = frappe.new_doc("Serienbrief Durchlauf")
		durchlauf.vorlage = doc.name
		durchlauf.iteration_doctype = iter_dt
		durchlauf.append(
			"iteration_objekte",
			{"iteration_doctype": iter_dt, "objekt": iter_name},
		)
		inline_override = frappe.parse_json(doc.get("inline_baustein_pfade") or "{}")
		durchlauf._inline_bp_cache = inline_override if isinstance(inline_override, dict) else {}
		inline_werte = frappe.parse_json(doc.get("inline_baustein_werte") or "{}")
		durchlauf._inline_bv_cache = inline_werte if isinstance(inline_werte, dict) else {}
		rows = durchlauf._get_iteration_rows()
		if rows:
			requirements = _collect_template_requirements(doc, iter_dt)
			real_context = durchlauf._build_context(
				rows[0],
				index=1,
				requirements=requirements,
				template=doc,
				total=1,
				strict_variables=False,
			)

	for name in names:
		try:
			block_doc = get_textbaustein(name, template=doc)
		except frappe.DoesNotExistError:
			previews[name] = _split_preview_error_marker(_("Textbaustein nicht gefunden"))
			continue
		if real_context is not None and durchlauf is not None:
			try:
				block_row = next(
					(
						row
						for row in (doc.get("textbausteine") or [])
						if cstr(getattr(row, "baustein", "")).strip() == block_doc.name
					),
					None,
				)
				block_key = frappe.scrub(block_doc.name) or "baustein"
				block_context = durchlauf._build_block_context(
					real_context, block_doc, block_row, block_key
				)
				segment = durchlauf._render_block_segment(block_doc, block_context)
				if segment and segment.get("type") == "html":
					previews[name] = segment.get("html") or ""
				elif segment and segment.get("preview_html"):
					previews[name] = segment.get("preview_html") or ""
				else:
					previews[name] = ""
				continue
			except Exception as exc:
				previews[name] = _split_preview_error_marker(exc)
				continue
		block_source = _get_block_template_source(block_doc).strip()
		if not block_source:
			previews[name] = ""
			continue
		block_defaults = _preview_defaults_for_block(
			block_doc,
			base_context=_split_preview_context(template_doc=doc),
			template_doc=doc,
		)
		previews[name] = _render_split_preview_source(
			block_source,
			extra_context={**template_defaults, **block_defaults},
			template_doc=doc,
		)

	# Normale Platzhalter bleiben im ProseMirror-Dokument atomare Roh-Tokens,
	# zeigen im Layoutmodus aber denselben gerenderten Wert wie die PDF-Vorschau.
	# Dadurch beeinflussen lange Pfade wie ``objekt.wohnung....first_name`` nicht
	# mehr künstlich Zeilen- und Seitenumbrüche.
	placeholder_context = {**template_defaults, **(real_context or {})}
	placeholder_previews: Dict[str, str] = {}
	for token in placeholder_tokens:
		placeholder_previews[token] = _render_split_preview_source(
			token,
			extra_context=placeholder_context,
			template_doc=doc,
		)

	return {"items": previews, "placeholders": placeholder_previews}


def _get_editor_print_format_name() -> str:
	default = "Serienbrief Dokument"
	try:
		if (
			frappe.db.exists("DocType", "Serienbrief Einstellungen")
			and frappe.get_meta("Serienbrief Einstellungen").get_field("editor_print_format")
		):
			configured = cstr(
				frappe.db.get_single_value("Serienbrief Einstellungen", "editor_print_format") or ""
			).strip()
			if configured and frappe.db.exists("Print Format", configured):
				return configured
	except Exception:
		pass
	return default


def _scope_print_format_css_for_editor(css: str) -> str:
	clean = re.sub(r"/\*.*?\*/", "", cstr(css), flags=re.S)
	out: list[str] = []
	pos = 0
	wrappers = (
		".print-format .serienbrief-root",
		".print-format",
		".serienbrief-root",
		".serienbrief-page",
	)

	def find_rule_end(start: int) -> int:
		depth = 1
		i = start
		while i < len(clean):
			if clean[i] == "{":
				depth += 1
			elif clean[i] == "}":
				depth -= 1
				if depth == 0:
					return i
			i += 1
		return -1

	def scope_selector(selector: str, root: str) -> str | None:
		sel = selector.strip()
		if not sel:
			return None
		if sel in {"body", "html", "html body"}:
			return root
		for wrapper in wrappers:
			if sel == wrapper:
				return root
			if sel.startswith(wrapper + " "):
				return root + " " + sel[len(wrapper) :].strip()
			if sel.startswith(wrapper + ":"):
				return root + sel[len(wrapper) :]
		return f"{root} {sel}"

	while pos < len(clean):
		brace = clean.find("{", pos)
		if brace < 0:
			break
		selector = clean[pos:brace].strip()
		end = find_rule_end(brace + 1)
		if end < 0:
			break
		body = clean[brace + 1 : end].strip()
		pos = end + 1
		if not selector or not body:
			continue
		if selector.startswith("@"):
			if selector.lower().startswith("@font-face"):
				out.append(f"{selector} {{{body}}}")
			continue
		scoped = [
			scope_selector(part, root)
			for part in selector.split(",")
			for root in (".tiptap-surface", ".baustein-preview-body")
		]
		scoped = [part for part in scoped if part]
		if scoped:
			out.append(f"{', '.join(scoped)} {{{body}}}")
	return "\n".join(out)


@frappe.whitelist()
def get_editor_print_format_css() -> Dict[str, str]:
	from mail_merge.install import get_serienbrief_margins

	print_format = _get_editor_print_format_name()
	try:
		html = frappe.db.get_value("Print Format", print_format, "html") or ""
	except Exception:
		html = ""
	style_blocks = re.findall(r"<style[^>]*>(.*?)</style>", html, flags=re.I | re.S)
	margins = get_serienbrief_margins()
	return {
		"print_format": print_format,
		"css": _scope_print_format_css_for_editor("\n".join(style_blocks)),
		"page_layout": {
			"pageWidthMm": 210,
			"pageHeightMm": 297,
			"marginTopMm": margins["margin_top"],
			"marginRightMm": margins["margin_right"],
			"marginBottomMm": margins["margin_bottom"],
			"marginLeftMm": margins["margin_left"],
		},
	}


@frappe.whitelist()
def render_editor_footer_html(template: str | None = None) -> Dict[str, str]:
	"""Rendert das Page-Footer-Snippet des Print Formats fuer die Editor-
	Layoutvorschau. Nutzt dieselbe Split-Preview-Mock-Pipeline wie die
	Baustein-Vorschau: ephemeres ``Serienbrief Dokument`` mit Vorlage-Bezug,
	``hv_serienbrief_split_preview``-Flag an, damit App-spezifische Hooks
	Preview-Aufrufe erkennen können.

	Liefert ``{html, error}`` — Fehler werden NICHT geworfen, damit die
	Vorschau auch bei kaputten Templates weiterläuft.
	"""
	template_name = cstr(template or "").strip()
	if not template_name:
		return {"html": "", "error": ""}
	if not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		return {"html": "", "error": _("Keine Leseberechtigung.")}

	print_format = _get_editor_print_format_name()
	try:
		pf_html = frappe.db.get_value("Print Format", print_format, "html") or ""
	except Exception as exc:
		return {"html": "", "error": cstr(exc)}

	ephemeral = frappe.new_doc("Serienbrief Dokument")
	ephemeral.vorlage = template_name
	# iteration_doctype / objekt bewusst leer; App-spezifische Hooks können
	# Preview-Aufrufe über das Split-Preview-Flag erkennen.

	previous_flag = frappe.flags.get("hv_serienbrief_split_preview")
	frappe.flags.hv_serienbrief_split_preview = True
	try:
		from mail_merge.mail_merge.utils.footer import render_document_footer_html

		if "render_document_footer_html" in pf_html:
			return {"html": cstr(render_document_footer_html(ephemeral)), "error": ""}
	except Exception as exc:
		return {"html": "", "error": cstr(exc)}
	finally:
		frappe.flags.hv_serienbrief_split_preview = previous_flag

	# Footer-Block aus dem Print Format ziehen (install.py: <div id="footer-html"…>).
	# Der Footer enthält verschachtelte <div>s (Bank-Zeile, Pfad-Zeile), daher
	# Tag-Balancing statt non-greedy Regex: vom Anfangs-<div id="footer-html"> die
	# passenden <div>/</div> mitzählen bis Depth 0.
	open_match = re.search(
		r'<div\s+id=["\']footer-html["\'][^>]*>',
		pf_html,
		flags=re.I,
	)
	if not open_match:
		return {"html": "", "error": ""}
	start = open_match.start()
	cursor = open_match.end()
	depth = 1
	tag_re = re.compile(r"<(/?)div\b[^>]*>", flags=re.I)
	while depth > 0:
		next_tag = tag_re.search(pf_html, cursor)
		if not next_tag:
			return {"html": "", "error": _("Footer-Block im Print Format ist nicht balanciert.")}
		depth += -1 if next_tag.group(1) else 1
		cursor = next_tag.end()
	footer_template = pf_html[start:cursor]

	previous_flag = frappe.flags.get("hv_serienbrief_split_preview")
	frappe.flags.hv_serienbrief_split_preview = True
	try:
		rendered = frappe.render_template(footer_template, {"doc": ephemeral})
		return {"html": rendered, "error": ""}
	except Exception as exc:
		return {"html": "", "error": cstr(exc)}
	finally:
		frappe.flags.hv_serienbrief_split_preview = previous_flag


@frappe.whitelist()
def render_template_preview_html(
	template: str | None = None, template_doc: Dict[str, Any] | None = None
) -> Dict[str, str]:
	doc = _load_template_doc(template, template_doc)
	_require_template_preview_permission(
		doc,
		supplied_template_doc=bool(template_doc),
	)
	html = _build_raw_template_html(doc)

	if not html:
		frappe.throw(_("Die Vorlage enthält keinen Inhalt."))

	return {"html": html}


@frappe.whitelist()
def copy_serienbrief_vorlage(
	template: str | None = None, new_title: str | None = None
) -> Dict[str, str]:
	template_name = (template or "").strip()
	target_title = (new_title or "").strip()

	if not template_name:
		frappe.throw(_("Bitte wählen Sie eine Vorlage, die kopiert werden soll."))

	if not target_title:
		frappe.throw(_("Bitte gib einen Titel für die neue Vorlage ein."))

	if not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu lesen."), frappe.PermissionError)

	if not frappe.has_permission("Serienbrief Vorlage", "create"):
		frappe.throw(_("Keine Berechtigung, eine neue Vorlage anzulegen."), frappe.PermissionError)

	source_doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	new_doc = frappe.copy_doc(source_doc)
	new_doc.title = target_title
	new_doc.name = None

	try:
		new_doc.insert()
	except DuplicateEntryError:
		frappe.throw(_("Eine Vorlage mit diesem Titel existiert bereits. Bitte wähle einen anderen Titel."))

	return {"name": new_doc.name, "title": new_doc.title}


@frappe.whitelist()
def create_serienbrief_vorlage(
	title: str | None = None,
	kategorie: str | None = None,
	haupt_verteil_objekt: str | None = None,
) -> Dict[str, str]:
	target_title = cstr(title or "").strip()
	target_kategorie = cstr(kategorie or "").strip()
	target_doctype = cstr(haupt_verteil_objekt or "").strip()

	if not target_title:
		frappe.throw(_("Bitte gib einen Titel für die neue Vorlage ein."))

	if not target_kategorie:
		frappe.throw(_("Bitte wähle einen Ordner für die neue Vorlage."))

	if not frappe.db.exists("Serienbrief Kategorie", target_kategorie):
		frappe.throw(_("Der gewählte Ordner existiert nicht."))

	if target_doctype and not frappe.db.exists("DocType", target_doctype):
		frappe.throw(_("Das gewählte Verteilobjekt existiert nicht."))

	if not frappe.has_permission("Serienbrief Vorlage", "create"):
		frappe.throw(_("Keine Berechtigung, eine neue Vorlage anzulegen."), frappe.PermissionError)

	doc = frappe.get_doc(
		{
			"doctype": "Serienbrief Vorlage",
			"title": target_title,
			"kategorie": target_kategorie,
			"haupt_verteil_objekt": target_doctype,
			"content_type": "HTML + Jinja",
			"content_position": "Nach Bausteinen",
			"html_content": "<p></p>",
			"jinja_content": "",
		}
	)

	try:
		doc.insert()
	except DuplicateEntryError:
		frappe.throw(_("Eine Vorlage mit diesem Titel existiert bereits. Bitte wähle einen anderen Titel."))

	return {"name": doc.name, "title": doc.title}


@frappe.whitelist()
def delete_serienbrief_vorlage(template: str | None = None) -> Dict[str, str]:
	template_name = (template or "").strip()

	if not template_name:
		frappe.throw(_("Bitte wählen Sie eine Vorlage, die gelöscht werden soll."))

	if not frappe.db.exists("Serienbrief Vorlage", template_name):
		frappe.throw(_("Die Vorlage existiert nicht (mehr)."))

	if not frappe.has_permission("Serienbrief Vorlage", "delete", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu löschen."), frappe.PermissionError)

	try:
		frappe.delete_doc("Serienbrief Vorlage", template_name)
	except frappe.LinkExistsError:
		frappe.throw(
			_(
				"Die Vorlage wird noch verwendet (z. B. in einem Serienbrief-Durchlauf) "
				"und kann nicht gelöscht werden."
			)
		)

	return {"name": template_name}


@frappe.whitelist()
def search_serienbrief_vorlagen(query: str | None = None, limit: int = 20) -> List[Dict[str, str]]:
	"""Suche Vorlagen per Volltext in Titel, Notizen und verknüpften Textbausteinen."""

	search_text = (query or "").strip()
	if not search_text:
		return []

	if len(search_text) < 3:
		frappe.throw(_("Bitte gib mindestens 3 Zeichen als Suchtext ein."))

	if not frappe.has_permission("Serienbrief Vorlage", "read"):
		frappe.throw(_("Keine Berechtigung, Serienbrief Vorlagen zu lesen."), frappe.PermissionError)

	limit_value = max(1, min(50, cint(limit or 20)))
	like_param = f"%{search_text}%"
	params = {"like": like_param, "limit": limit_value}

	templates = frappe.db.sql(
		"""
		select
			template.name,
			template.title,
			template.description,
			template.content,
			template.html_content,
			template.jinja_content,
			template.modified
		from `tabSerienbrief Vorlage` template
		where template.docstatus < 2
		  and (
			  template.title like %(like)s
			  or template.description like %(like)s
			  or template.content like %(like)s
			  or template.html_content like %(like)s
			  or template.jinja_content like %(like)s
			  or exists (
				  select 1
				  from `tabSerienbrief Vorlagenbaustein` vb
				  join `tabSerienbrief Textbaustein` block on block.name = vb.baustein
				  where vb.parent = template.name
				    and (
						block.title like %(like)s
						or block.text_content like %(like)s
						or block.html_content like %(like)s
						or block.jinja_content like %(like)s
				    )
			  )
		  )
		order by template.modified desc
		limit %(limit)s
		""",
		params,
		as_dict=True,
	)

	if not templates:
		return []

	template_names = [tpl["name"] for tpl in templates]
	blocks_by_template = _load_blocks_for_templates(template_names)

	results: list[dict[str, str]] = []
	for tpl in templates:
		snippet, source = _extract_snippet(search_text, tpl, blocks_by_template.get(tpl["name"], []))
		results.append(
			{
				"name": tpl["name"],
				"title": tpl.get("title") or tpl["name"],
				"description": tpl.get("description") or "",
				"matched_block": source or "",
				"snippet": snippet or "",
			}
		)

	return results


def _load_blocks_for_templates(template_names: List[str]) -> Dict[str, List[Dict[str, Any]]]:
	if not template_names:
		return {}

	links = frappe.get_all(
		"Serienbrief Vorlagenbaustein",
		filters={"parent": ["in", template_names]},
		fields=["parent", "baustein"],
	)
	block_names = [link.get("baustein") for link in links if link.get("baustein")]

	blocks = []
	if block_names:
		blocks = frappe.get_all(
			"Serienbrief Textbaustein",
			filters={"name": ["in", block_names]},
			fields=["name", "title", "text_content", "html_content", "jinja_content"],
		)

	block_by_name = {block.get("name"): block for block in blocks}
	blocks_by_template: Dict[str, List[Dict[str, Any]]] = {}
	for link in links:
		block = block_by_name.get(link.get("baustein"))
		if not block:
			continue
		blocks_by_template.setdefault(link.get("parent"), []).append(block)

	return blocks_by_template


def _extract_snippet(
	search_text: str, template_row: Dict[str, Any], blocks: List[Dict[str, Any]] | None = None
) -> tuple[str | None, str | None]:
	text_sources: list[tuple[str, str]] = []

	if template_row.get("title"):
		text_sources.append((_("Titel"), _normalize_text(template_row.get("title"))))

	if template_row.get("description"):
		text_sources.append((_("Interne Notiz"), _normalize_text(template_row.get("description"))))

	if template_row.get("content"):
		text_sources.append((_("Standardtext"), _normalize_text(template_row.get("content"))))
	if template_row.get("html_content"):
		text_sources.append((_("HTML"), _normalize_text(template_row.get("html_content"))))
	if template_row.get("jinja_content"):
		text_sources.append((_("Jinja"), _normalize_text(template_row.get("jinja_content"))))

	for block in blocks or []:
		label = block.get("title") or block.get("name")
		for field in ("text_content", "html_content", "jinja_content"):
			raw = block.get(field)
			if raw:
				normalized = _normalize_text(raw)
				if normalized:
					text_sources.append((label, normalized))

	for label, text in text_sources:
		snippet = _build_snippet(text, search_text)
		if snippet:
			return snippet, label

	return None, None


def _normalize_text(value: Any) -> str:
	text = cstr(value or "")
	text = re.sub(r"<[^>]+>", " ", text)
	text = re.sub(r"\s+", " ", text)
	return text.strip()


def _build_snippet(text: str, query: str, context: int = 60) -> str | None:
	if not text or not query:
		return None

	haystack = text.lower()
	needle = query.lower()
	idx = haystack.find(needle)
	if idx == -1:
		return None

	start = max(0, idx - context)
	end = min(len(text), idx + len(query) + context)

	snippet = text[start:end].strip()
	if start > 0:
		snippet = f"... {snippet}"
	if end < len(text):
		snippet = f"{snippet} ..."
	return snippet


# ---------------------------------------------------------------------------
# Read-only-Endpunkte für den neuen React-Serienbrief-Editor (Beta).
# Liefern den Vorlagen-Baum und einen einzelnen Vorlagen-Inhalt. Werden vom
# iframe-UI über die postMessage-Bridge (page/serienbrief_editor) aufgerufen.
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_editor_tree() -> Dict[str, Any]:
	"""Kategorien (flach, nach Titel sortiert) mit ihren direkt zugeordneten
	Vorlagen — Datenquelle für den Navigator-Baum im React-Editor."""
	if not frappe.has_permission("Serienbrief Vorlage", "read"):
		frappe.throw(_("Keine Berechtigung, Serienbrief Vorlagen zu lesen."), frappe.PermissionError)

	categories = frappe.get_all(
		"Serienbrief Kategorie",
		fields=["name", "title"],
		order_by="title asc",
	)

	templates = frappe.get_all(
		"Serienbrief Vorlage",
		filters={"docstatus": ["<", 2]},
		fields=["name", "title", "kategorie", "modified"],
		order_by="title asc",
	)

	by_cat: Dict[str, List[Dict[str, str]]] = {}
	for t in templates:
		by_cat.setdefault(t.kategorie or "", []).append(
			{
				"id": t.name,
				"title": t.title,
				"modified": pretty_date(t.modified),
				"modified_iso": t.modified.isoformat() if t.modified else None,
			}
		)

	groups: List[Dict[str, Any]] = []
	for cat in categories:
		items = by_cat.get(cat.name, [])
		if not items:
			continue
		groups.append(
			{"key": cat.name, "label": cat.title or cat.name, "count": len(items), "templates": items}
		)

	uncategorized = by_cat.get("", [])
	if uncategorized:
		groups.append(
			{
				"key": "__none__",
				"label": _("Ohne Ordner"),
				"count": len(uncategorized),
				"templates": uncategorized,
			}
		)

	return {"groups": groups, "total": len(templates)}


def _editor_template_payload(doc) -> Dict[str, Any]:
	"""Serialisiert auch einen nur im Speicher veränderten Vorlagenstand für den Editor."""
	if doc.content_type == "HTML + Jinja":
		html = doc.html_content or ""
	else:
		html = doc.content or ""

	kategorie_label = ""
	if doc.kategorie:
		kategorie_label = (
			frappe.db.get_value("Serienbrief Kategorie", doc.kategorie, "title") or doc.kategorie
		)

	can_write = 1 if frappe.has_permission("Serienbrief Vorlage", "write", doc=doc.name) else 0

	# Werte (Text-Typen) + Pfade (Doctype-Typen) zu den Variablen-Definitionen mergen,
	# damit der Editor sie anzeigen/bearbeiten kann. variablen_werte = {key:{value,path}},
	# pfad_zuordnung = {key:path}; key = scrub(variable).
	werte = _parse_path_mapping(doc.get("variablen_werte"))
	pfade = _parse_path_mapping(doc.get("pfad_zuordnung"))
	variables = []
	for v in doc.variables or []:
		if not getattr(v, "variable", None):
			continue
		key = frappe.scrub(v.variable)
		entry = werte.get(key) if isinstance(werte.get(key), dict) else {}
		variables.append(
			{
				"variable": v.variable,
				"label": v.label or v.variable,
				"type": v.variable_type,
				"reference_doctype": getattr(v, "reference_doctype", None),
				"optional": 1 if int(getattr(v, "optional", 0) or 0) else 0,
				"beschreibung": v.beschreibung,
				"value": (entry or {}).get("value") if entry else (werte.get(key) if not isinstance(werte.get(key), dict) else None),
				"path": pfade.get(key) or ((entry or {}).get("path") if entry else None),
			}
		)
	variablenbelegungen = []
	for row in doc.get("variablenbelegungen") or []:
		label = cstr(getattr(row, "bezeichnung", "") or "").strip()
		if not label:
			continue
		variablenbelegungen.append(
			{
				"label": label,
				"is_default": bool(cint(getattr(row, "ist_standard", 0))),
				"values": _normalize_variablenbelegung_values(getattr(row, "werte", None)),
			}
		)

	return {
		"id": doc.name,
		"title": doc.title,
		"kategorie": doc.kategorie,
		"kategorie_label": kategorie_label,
		"haupt_verteil_objekt": doc.haupt_verteil_objekt,
		"content_type": doc.content_type,
		"content_position": doc.content_position,
		"html": html,
		"modified": pretty_date(doc.modified),
		"modified_by": doc.modified_by,
		"can_write": can_write,
		"variables": variables,
		"variable_assignments": variablenbelegungen,
		# Pro-Baustein Input-Pfad-Overrides für inline eingefügte Bausteine
		# (für Doctype-/Doctype-Liste-Variablen).
		"baustein_pfade": _parse_path_mapping(doc.get("inline_baustein_pfade")),
		# Pro-Baustein Werte (Text / Bool) für inline eingefügte Bausteine.
		# Struktur identisch zu baustein_pfade: { "<Baustein>": { "<Variable>": <Wert> } }.
		"baustein_werte": _parse_path_mapping(doc.get("inline_baustein_werte")),
		# Pro-Baustein Output-Key aus Serienbrief Vorlagenbaustein.baustein_key.
		"baustein_keys": _get_editor_baustein_keys(doc),
	}


@frappe.whitelist()
def get_editor_template(name: str | None = None) -> Dict[str, Any]:
	"""Einzelne Vorlage für die Anzeige im React-Editor (read-only)."""
	template_name = (name or "").strip()
	if not template_name:
		frappe.throw(_("Bitte eine Vorlage angeben."))

	if not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu lesen."), frappe.PermissionError)

	return _editor_template_payload(frappe.get_doc("Serienbrief Vorlage", template_name))


_VARIABLE_TEXT_TYPES = {"Text", "String", "Zahl", "Bool", "Datum"}


def _normalize_variablenbelegung_values(
	raw: str | Dict[str, Any] | None,
	*,
	known_variables: set[str] | None = None,
) -> Dict[str, Dict[str, Any]]:
	"""Normalisiert das persistierte Profilformat ``{variable: {value|path}}``.

	Unbekannte Variablen werden beim Speichern entfernt. Dadurch bleiben Profile
	nach dem Löschen oder Umbenennen einer Variablendefinition verwendbar, ohne
	veraltete Schlüssel in neue Durchläufe zu übernehmen.
	"""
	try:
		data = frappe.parse_json(raw) if isinstance(raw, str) else raw
	except Exception:
		data = {}
	if not isinstance(data, dict):
		return {}
	normalized: Dict[str, Dict[str, Any]] = {}
	for raw_key, raw_entry in data.items():
		key = frappe.scrub(cstr(raw_key or "").strip())
		if not key or (known_variables is not None and key not in known_variables):
			continue
		entry = raw_entry if isinstance(raw_entry, dict) else {"value": raw_entry}
		path = cstr(entry.get("path") or "").strip()
		if path:
			normalized[key] = {"path": path}
		elif "value" in entry:
			# Auch leer/False/0 bewusst erhalten: Ein Profil ist ein vollständiger
			# Belegungssatz und muss einen vorherigen Wert gezielt leeren können.
			normalized[key] = {"value": entry.get("value")}
	return normalized


def _apply_editor_variablenbelegungen(doc, assignments) -> None:
	data = frappe.parse_json(assignments) if isinstance(assignments, str) else assignments
	if not isinstance(data, list):
		frappe.throw(_("Variablenbelegungen müssen als Liste übergeben werden."))
	known_variables = {
		frappe.scrub(cstr(getattr(row, "variable", "") or "").strip())
		for row in (doc.get("variables") or [])
		if cstr(getattr(row, "variable", "") or "").strip()
	}
	rows = []
	for item in data:
		if not isinstance(item, dict):
			continue
		label = cstr(item.get("label") or item.get("bezeichnung") or "").strip()
		if not label:
			continue
		values = _normalize_variablenbelegung_values(
			item.get("values") if "values" in item else item.get("werte"),
			known_variables=known_variables,
		)
		rows.append(
			{
				"bezeichnung": label,
				"ist_standard": 1 if item.get("is_default") or item.get("ist_standard") else 0,
				"werte": frappe.as_json(values) if values else "",
			}
		)
	doc.set("variablenbelegungen", rows)


def _apply_editor_variables(doc, variables) -> None:
	"""Variablen-Definitionen (JSON-Array vom Editor) auf das Doc anwenden: baut die
	variables-Child-Tabelle + variablen_werte (Werte) + pfad_zuordnung (Doctype-Pfade) neu.

	Der Editor sendet das ``optional``-Feld aktuell NICHT mit (kein UI dafuer).
	Damit wir bestehende DB-Werte nicht jedes Mal mit 0 ueberschreiben: existing
	optional-Werte pro Variablenname vorab cachen und beim Rebuild beibehalten,
	wenn der Editor das Feld nicht explizit setzt.
	"""
	defs = frappe.parse_json(variables)
	if not isinstance(defs, list):
		return
	# Bestehende optional-Werte (pro Variablenname) merken, damit sie nicht
	# beim Editor-Render zurueckgesetzt werden.
	existing_optional: dict[str, int] = {}
	for existing_row in doc.get("variables") or []:
		ename = cstr(getattr(existing_row, "variable", "") or "").strip()
		if ename:
			existing_optional[ename] = int(getattr(existing_row, "optional", 0) or 0)

	rows, werte, pfade = [], {}, {}
	for d in defs:
		if not isinstance(d, dict):
			continue
		vname = cstr(d.get("variable")).strip()
		if not vname:
			continue
		vtype = cstr(d.get("variable_type") or d.get("type") or "Text").strip() or "Text"
		# optional: wenn Editor explizit liefert (key vorhanden) → das nehmen.
		# Sonst: DB-Wert beibehalten. Sonst (neue Variable): 0.
		if "optional" in d:
			opt_val = 1 if d.get("optional") else 0
		else:
			opt_val = existing_optional.get(vname, 0)
		rows.append(
			{
				"variable": vname,
				"variable_type": vtype,
				"reference_doctype": d.get("reference_doctype") or None,
				"label": d.get("label") or None,
				"optional": opt_val,
				"beschreibung": d.get("beschreibung") or None,
			}
		)
		key = frappe.scrub(vname)
		if vtype in _VARIABLE_TEXT_TYPES:
			val = d.get("value")
			if val not in (None, ""):
				werte[key] = {"value": val}
		else:
			# Doctype-Variablen: fest gewählter Datensatz (Name bzw. Namensliste)
			# oder Pfad ab dem Objekt — nie beides.
			record = d.get("value")
			if isinstance(record, str):
				record = record.strip()
			p = cstr(d.get("path")).strip()
			if record not in (None, "", []):
				werte[key] = {"value": record}
			elif p:
				pfade[key] = p
	doc.set("variables", rows)
	doc.variablen_werte = frappe.as_json(werte) if werte else ""
	doc.pfad_zuordnung = frappe.as_json(pfade) if pfade else ""


def _extract_editor_inline_block_names(source: str | None) -> list[str]:
	pattern = re.compile(r"\{\{\s*(?:baustein|textbaustein)\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")
	names: list[str] = []
	seen: set[str] = set()
	for match in pattern.finditer(cstr(source or "")):
		name = cstr(match.group(1)).strip()
		if not name or name in seen:
			continue
		seen.add(name)
		names.append(name)
	return names


def _parse_string_mapping(raw) -> dict[str, str]:
	data = _parse_path_mapping(raw)
	clean: dict[str, str] = {}
	for key, value in data.items():
		k = cstr(key).strip()
		v = cstr(value).strip()
		if k and v:
			clean[k] = v
	return clean


def _get_editor_baustein_keys(doc) -> dict[str, str]:
	keys: dict[str, str] = {}
	for row in doc.get("textbausteine") or []:
		block_name = cstr(getattr(row, "baustein", None) or "").strip()
		if not block_name or block_name in keys:
			continue
		key = cstr(getattr(row, "baustein_key", None) or "").strip()
		keys[block_name] = key or frappe.scrub(block_name)
	return keys


def _apply_editor_baustein_keys(doc, source: str | None, baustein_keys: str | dict | None) -> None:
	keys = _parse_string_mapping(baustein_keys)
	inline_names = _extract_editor_inline_block_names(source)
	target_names = inline_names or list(keys.keys())
	if not target_names:
		return

	rows_by_block: dict[str, Any] = {}
	for row in doc.get("textbausteine") or []:
		block_name = cstr(getattr(row, "baustein", None) or "").strip()
		if block_name and block_name not in rows_by_block:
			rows_by_block[block_name] = row

	for block_name in target_names:
		if not block_name:
			continue
		row = rows_by_block.get(block_name)
		if row is None:
			row = doc.append("textbausteine", {"baustein": block_name})
			rows_by_block[block_name] = row
		if block_name in keys:
			row.baustein_key = keys[block_name]


@frappe.whitelist()
def save_editor_template(
	name: str | None = None,
	html: str | None = None,
	baustein_pfade: str | None = None,
	baustein_werte: str | None = None,
	baustein_keys: str | None = None,
	variables: str | None = None,
	variable_assignments: str | None = None,
	title: str | None = None,
	restored_from_version: str | None = None,
	force_new_version: int | str = 0,
) -> Dict[str, Any]:
	"""Editor-Inhalt zurück in die Vorlage schreiben (content bzw. html_content je
	nach content_type). validate() sanitisiert Rich-Text automatisch.
	baustein_pfade (JSON) = Pro-Baustein Input-Pfad-Overrides für inline Bausteine
	  (Doctype-Variablen).
	baustein_werte (JSON) = Pro-Baustein Werte für Text-/Bool-Variablen inline; selbes
	  Format { "<Baustein>": { "<Variable>": <Wert> } }.
	baustein_keys (JSON) = Pro-Baustein Output-Key für inline Bausteine.
	variables (JSON-Array) = Variablen-Definitionen inkl. Wert (Text) / Pfad (Doctype);
	rebaut die variables-Child-Tabelle + variablen_werte + pfad_zuordnung.
	variable_assignments (JSON-Array) = benannte, wiederverwendbare Belegungssätze."""
	template_name = (name or "").strip()
	if not template_name:
		frappe.throw(_("Bitte eine Vorlage angeben."))

	if not frappe.has_permission("Serienbrief Vorlage", "write", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu bearbeiten."), frappe.PermissionError)

	doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	restored_version = None
	if cstr(restored_from_version or "").strip():
		restored_version = _require_template_version(
			cstr(restored_from_version or "").strip(), template_name
		)
	new_html = cstr(html or "")
	if doc.content_type == "HTML + Jinja":
		doc.html_content = new_html
	else:
		doc.content = new_html
	if baustein_keys is not None:
		_apply_editor_baustein_keys(doc, new_html, baustein_keys)
	if baustein_pfade is not None:
		# normalisiert als JSON-String ablegen (nur Dicts akzeptieren)
		parsed = _parse_path_mapping(baustein_pfade)
		doc.inline_baustein_pfade = frappe.as_json(parsed) if parsed else ""
	if baustein_werte is not None:
		# Werte (Text/Bool) sind primitive JSON-Typen; _parse_path_mapping akzeptiert
		# generische Dict-of-Dicts und prüft NICHT, ob die Inner-Values Strings sind.
		parsed_w = _parse_path_mapping(baustein_werte)
		doc.inline_baustein_werte = frappe.as_json(parsed_w) if parsed_w else ""
	if variables is not None:
		_apply_editor_variables(doc, variables)
	if variable_assignments is not None:
		_apply_editor_variablenbelegungen(doc, variable_assignments)
	new_title = cstr(title).strip() if title is not None else ""
	if new_title and new_title != cstr(doc.title).strip():
		doc.title = new_title
	if restored_version:
		# A proposal/restoration includes per-template block fixations. Carry them
		# over with its content; the shared blocks themselves are never restored.
		snapshot = _parse_version_snapshot(restored_version.snapshot)
		doc.baustein_versionen = snapshot.get("baustein_versionen")
		if restored_version.get("assistant_created") or cstr(restored_version.get("source")).startswith("KI-"):
			doc.assistant_created = 1
		# Erst der explizite Speichervorgang erzeugt die neue Version samt Herkunftskante.
		doc.flags.version_source = "Wiederherstellung"
		doc.flags.version_restored_from = restored_version.name
		doc.flags.version_label = _("Wiederhergestellt aus Version {0}").format(
			restored_version.version_number
		)
		doc.flags.force_template_version = True
	elif cint(force_new_version):
		# Bewusster Meilenstein: nie mit dem laufenden 15-Minuten-Arbeitsstand verschmelzen.
		doc.flags.version_source = "Gespeichert"
		doc.flags.force_template_version = True
	doc.save()

	# autoname = format:{title}: der Name IST der Titel. Bei Titeländerung umbenennen,
	# damit Name/Titel konsistent bleiben und verlinkte Durchläufe (vorlage) mitgezogen
	# werden. rename_doc aktualisiert alle Link-Referenzen.
	if new_title and new_title != doc.name:
		try:
			frappe.rename_doc(
				"Serienbrief Vorlage", doc.name, new_title, merge=False, show_alert=False
			)
		except frappe.DuplicateEntryError:
			frappe.throw(
				_("Eine Vorlage mit dem Titel „{0}\" existiert bereits. Bitte einen anderen Titel wählen.").format(
					new_title
				)
			)
		doc = frappe.get_doc("Serienbrief Vorlage", new_title)

	return {"id": doc.name, "title": doc.title, "modified": pretty_date(doc.modified)}


def _require_template_version(version_name: str, template_name: str):
	return versioning.require_version(TEMPLATE_VERSION_SPEC, version_name, template_name)


_version_metadata = versioning.version_metadata
_version_delete_block_reason = versioning.delete_block_reason
_version_rows_with_delete_metadata = versioning.rows_with_delete_metadata


@frappe.whitelist()
def get_editor_versions(template: str | None = None) -> Dict[str, Any]:
	"""Nummerierte Snapshot-Historie einer Vorlage, neueste Version zuerst."""
	template_name = cstr(template or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Versionshistorie zu lesen."), frappe.PermissionError)
	if not _version_doctype_available():
		return {"items": [], "current_hash": ""}
	from mail_merge.mail_merge.utils.template_history import enrich_history

	return enrich_history(versioning.list_versions(
		TEMPLATE_VERSION_SPEC,
		frappe.get_doc("Serienbrief Vorlage", template_name),
		evidence_names=_versions_used_by_documents(template_name),
	), template_name)


@frappe.whitelist()
def group_editor_versions(template, versions):
	from mail_merge.mail_merge.utils.template_history import group_versions

	return group_versions(template, versions)


@frappe.whitelist()
def ungroup_editor_versions(template, version):
	from mail_merge.mail_merge.utils.template_history import ungroup_versions

	return ungroup_versions(template, version)


@frappe.whitelist()
def get_editor_version_usage(template, version=None, include_group=1, kind="documents", offset=0, limit=20):
	from mail_merge.mail_merge.utils.template_history import version_usage

	return version_usage(template, version, include_group=include_group, kind=kind, offset=offset, limit=limit)


@frappe.whitelist()
def update_editor_version(
	template: str | None = None,
	version: str | None = None,
	label: str | None = None,
	is_protected: int | str | bool | None = None,
) -> Dict[str, Any]:
	"""Bearbeitet nur die kuratierten Metadaten; der Snapshot bleibt unveraenderlich."""
	template_name = cstr(template or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "write", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Versionshistorie zu bearbeiten."), frappe.PermissionError)
	doc = _require_template_version(cstr(version or "").strip(), template_name)
	versioning.update_version_metadata(doc, label=label, is_protected=is_protected)
	items = get_editor_versions(template_name).get("items") or []
	return next((item for item in items if item.get("name") == doc.name), _version_metadata(doc))


@frappe.whitelist()
def delete_editor_version(
	template: str | None = None, version: str | None = None
) -> Dict[str, Any]:
	"""Löscht nur entbehrliche historische Versionen; Nummern werden nie neu vergeben."""
	template_name = cstr(template or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "write", doc=template_name):
		frappe.throw(_("Keine Berechtigung, Versionen dieser Vorlage zu löschen."), frappe.PermissionError)
	frappe.db.get_value("Serienbrief Vorlage", template_name, "name", for_update=True)
	version_doc = _require_template_version(cstr(version or "").strip(), template_name)
	return versioning.delete_version(
		TEMPLATE_VERSION_SPEC,
		version_doc,
		template_name,
		evidence_names=_versions_used_by_documents(template_name),
	)


def _versions_used_by_documents(template_name: str) -> set[str]:
	"""Versionen, mit denen Briefe erzeugt wurden oder die ein Durchlauf rendern soll."""
	used: set[str] = set()
	for doctype in ("Serienbrief Dokument", "Serienbrief Durchlauf"):
		if frappe.get_meta(doctype).has_field("vorlagenversion"):
			used.update(
				frappe.get_all(
					doctype,
					filters={"vorlage": template_name, "vorlagenversion": ["is", "set"]},
					pluck="vorlagenversion",
					distinct=True,
				)
			)
	return used


def _apply_template_snapshot(doc, snapshot: Dict[str, Any]) -> None:
	versioning.apply_snapshot(TEMPLATE_VERSION_SPEC, doc, snapshot)


@frappe.whitelist()
def restore_editor_version(
	template: str | None = None, version: str | None = None
) -> Dict[str, Any]:
	"""Lädt einen Snapshot nur als ungespeicherten Editor-Entwurf, ohne DB-Mutation.

	Bausteine werden dabei nicht zurückgesetzt: sie sind eigenständig versioniert
	und wirken in allen Vorlagen auf ihrem aktuellen Stand.
	"""
	template_name = cstr(template or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "write", doc=template_name):
		frappe.throw(_("Keine Berechtigung, diese Vorlage wiederherzustellen."), frappe.PermissionError)
	version_doc = _require_template_version(cstr(version or "").strip(), template_name)
	snapshot = _parse_version_snapshot(version_doc.snapshot)
	doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	_apply_template_snapshot(doc, snapshot)
	payload = _editor_template_payload(doc)
	payload["restored_from_version"] = version_doc.name
	payload["restored_from_number"] = cint(version_doc.version_number)
	return payload


@frappe.whitelist()
def render_editor_version_preview(
	template: str | None = None,
	version: str | None = None,
	iteration_doctype: str | None = None,
	iteration_objekt: str | None = None,
	druck_schwarz_weiss: int | str = 0,
	preview_values=None,
	placeholder_mode: int | str = 0,
) -> Dict[str, Any]:
	"""PDF-nahe Vorschau eines historischen Snapshots ohne DB-Mutation.

	Bausteine erscheinen im Stand der Stückliste dieser Version; Versionen ohne
	Stückliste (vor Einführung der Baustein-Historie) zeigen aktuelle Bausteine.
	"""
	from mail_merge.mail_merge.utils.textbaustein_loader import pinned_textbausteine
	from mail_merge.mail_merge.utils.textbaustein_versions import pinned_docs_from_bill

	template_name = cstr(template or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		frappe.throw(_("Keine Berechtigung, diese Vorlagenversion anzusehen."), frappe.PermissionError)
	version_doc = _require_template_version(cstr(version or "").strip(), template_name)
	snapshot = _parse_version_snapshot(version_doc.snapshot)
	doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	_apply_template_snapshot(doc, snapshot)
	from mail_merge.mail_merge.utils.preview_diagnostics import PreviewInputError, apply_preview_values, preview_error, preview_inputs

	try:
		apply_preview_values(doc, preview_values)
	except PreviewInputError as exc:
		return {"ready": False, "pdf_base64": "", "mode": "input", "inputs": preview_inputs(doc), "errors": [preview_error(exc, doc)]}
	with pinned_textbausteine(pinned_docs_from_bill(version_doc.get("textbaustein_versionen"))):
		return render_template_preview_pdf(
			template_doc=doc.as_dict(),
			iteration_doctype=cstr(iteration_doctype or "").strip() or None,
			iteration_objekt=cstr(iteration_objekt or "").strip() or None,
			split_preview=not bool(cstr(iteration_objekt or "").strip()),
			druck_schwarz_weiss=druck_schwarz_weiss,
			placeholder_mode=placeholder_mode,
		)


def _plain_snapshot_text(snapshot: Dict[str, Any]) -> str:
	html = _snapshot_content(snapshot)
	html = re.sub(r"<\s*br\s*/?\s*>", "\n", html, flags=re.I)
	html = re.sub(r"</\s*(p|div|li|tr|h[1-6])\s*>", "\n", html, flags=re.I)
	return re.sub(r"[ \t]+", " ", strip_html_tags(html)).strip()


_word_diff = versioning.word_diff


@frappe.whitelist()
def compare_editor_version(
	template: str | None = None, version: str | None = None
) -> Dict[str, Any]:
	"""Semantischer Vergleich einer historischen Version mit dem aktuellen Stand."""
	from mail_merge.mail_merge.utils.textbaustein_versions import bill_changes

	template_name = cstr(template or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		frappe.throw(_("Keine Berechtigung, Vorlagenversionen zu vergleichen."), frappe.PermissionError)
	version_doc = _require_template_version(cstr(version or "").strip(), template_name)
	before = _parse_version_snapshot(version_doc.snapshot)
	after = _build_template_snapshot(frappe.get_doc("Serienbrief Vorlage", template_name))
	sections = _snapshot_change_sections(before, after)
	# Baustein-Inhalte stehen nicht im Vorlagen-Snapshot; Abweichungen kommen aus der Stückliste.
	changed_blocks = bill_changes(version_doc.get("textbaustein_versionen"))
	if changed_blocks and _("Bausteine") not in sections:
		sections = [s for s in sections if s != _("Keine inhaltliche Aenderung")] + [_("Bausteine")]
	return {
		"from": _version_metadata(version_doc, current_hash=_snapshot_hash(after)),
		"to": {"label": _("Aktueller Stand"), "content_hash": _snapshot_hash(after)},
		"sections": sections,
		"diff": _word_diff(_plain_snapshot_text(before), _plain_snapshot_text(after)),
		"textbaustein_changes": changed_blocks,
		"stats": {
			"variables_before": len(before.get("variables") or []),
			"variables_after": len(after.get("variables") or []),
			"blocks_before": len(before.get("textbausteine") or []),
			"blocks_after": len(after.get("textbausteine") or []),
		},
	}


@frappe.whitelist()
def get_template_textbaustein_versions(template: str | None = None) -> List[Dict[str, Any]]:
	"""Je verwendetem Baustein: fixierte Version (oder aktuell) und neueste Version."""
	template_name = cstr(template or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "read", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu lesen."), frappe.PermissionError)
	doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	items = []
	for name in textbaustein_versions.collect_textbaustein_names(doc):
		fixed = fixed_version_number(doc, name)
		latest = versioning.latest_version(textbaustein_versions.SPEC, name)
		latest_number = cint(latest.version_number) if latest else None
		items.append(
			{
				"baustein": name,
				"fixierte_version": fixed or None,
				"neueste_version": latest_number,
				"veraltet": bool(fixed and latest_number and fixed < latest_number),
			}
		)
	return items


@frappe.whitelist()
def set_template_textbaustein_version(
	template: str | None = None, baustein: str | None = None, version: int | str | None = None
) -> List[Dict[str, Any]]:
	"""Fixiert einen Baustein der Vorlage auf eine Versionsnummer; leer = wieder aktuell."""
	template_name = cstr(template or "").strip()
	block_name = cstr(baustein or "").strip()
	if not template_name or not frappe.has_permission("Serienbrief Vorlage", "write", doc=template_name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu bearbeiten."), frappe.PermissionError)
	doc = frappe.get_doc("Serienbrief Vorlage", template_name)
	number = cint(version)
	if number and block_name not in textbaustein_versions.collect_textbaustein_names(doc):
		frappe.throw(_("Textbaustein {0} wird in dieser Vorlage nicht verwendet.").format(block_name))
	fixed = parse_fixed_versions(doc.get("baustein_versionen"))
	if number:
		fixed[block_name] = number
	else:
		fixed.pop(block_name, None)
	doc.baustein_versionen = json.dumps(fixed, ensure_ascii=False) if fixed else None
	doc.save()
	return get_template_textbaustein_versions(template_name)


# Erlaubte Raster-Bildformate, erkannt an Magic-Bytes (SVG bewusst NICHT — XSS-Risiko, da
# das Bild später von Chrome im PDF-Render geladen wird). (sig_prefix, extension).
_IMAGE_SIGNATURES = (
	(b"\x89PNG\r\n\x1a\n", "png"),
	(b"\xff\xd8\xff", "jpg"),
	(b"GIF87a", "gif"),
	(b"GIF89a", "gif"),
)
_MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB


def _detect_image_ext(content: bytes) -> str | None:
	for sig, ext in _IMAGE_SIGNATURES:
		if content.startswith(sig):
			return ext
	# WebP: "RIFF"...."WEBP"
	if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
		return "webp"
	return None


@frappe.whitelist()
def upload_editor_image(
	filename: str | None = None,
	content_base64: str | None = None,
	template: str | None = None,
) -> Dict[str, str]:
	"""Bild aus dem React-Editor in den Frappe-File-Store legen, gibt die /files/…-URL zurück.

	Base64 nur im Transit; gespeichert wird die URL (kein Base64-Bloat in der Vorlage,
	Chrome holt das Bild beim PDF-Render serverseitig über die public URL). Gehärtet:
	doc-spezifische Schreibrechte, Magic-Byte-MIME-Prüfung (nur Raster, kein SVG),
	Größenlimit, an die Vorlage angehängt.
	"""
	# Berechtigung: doc-spezifisch, wenn eine Vorlage angegeben ist; sonst generisch.
	template_name = (template or "").strip()
	if template_name:
		if not frappe.has_permission("Serienbrief Vorlage", "write", doc=template_name):
			frappe.throw(_("Keine Berechtigung, diese Vorlage zu bearbeiten."), frappe.PermissionError)
	elif not frappe.has_permission("Serienbrief Vorlage", "write"):
		frappe.throw(_("Keine Berechtigung, Bilder hochzuladen."), frappe.PermissionError)

	raw = (content_base64 or "").strip()
	if not raw:
		frappe.throw(_("Kein Bildinhalt übergeben."))
	# evtl. Data-URL-Präfix (data:image/png;base64,…) abschneiden
	if raw.lower().startswith("data:") and "," in raw:
		raw = raw.split(",", 1)[1]
	try:
		content = base64.b64decode(raw, validate=True)
	except Exception:
		frappe.throw(_("Ungültiger Bildinhalt."))

	if len(content) > _MAX_IMAGE_BYTES:
		frappe.throw(_("Bild zu groß (max. {0} MB).").format(_MAX_IMAGE_BYTES // (1024 * 1024)))

	ext = _detect_image_ext(content)
	if not ext:
		frappe.throw(_("Nicht unterstütztes Bildformat (erlaubt: PNG, JPG, GIF, WebP)."))

	# Dateiname säubern und Endung an das erkannte Format angleichen.
	base_name = cstr(filename or "bild")
	base_name = re.sub(r"[^\w.\-]+", "_", base_name).rsplit(".", 1)[0][:80] or "bild"
	fname = f"{base_name}.{ext}"

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": fname,
			# public: Chrome muss das Bild beim PDF-Render ohne Auth laden können.
			"is_private": 0,
			"content": content,
			# An die Vorlage hängen (Tracking/Cleanup), wenn vorhanden.
			"attached_to_doctype": "Serienbrief Vorlage" if template_name else None,
			"attached_to_name": template_name or None,
		}
	)
	file_doc.save(ignore_permissions=True)
	return {"file_url": file_doc.file_url, "file_name": file_doc.file_name}


def _parse_path_mapping(raw) -> Dict[str, str]:
	"""JSON-Pfad-Mapping ({var: path}) sicher als Dict parsen."""
	if not raw:
		return {}
	data = frappe.parse_json(raw) if isinstance(raw, str) else raw
	return data if isinstance(data, dict) else {}


def _baustein_preview(text: str, limit: int = 160) -> str:
	plain = re.sub(r"\s+", " ", strip_html_tags(cstr(text or ""))).strip()
	return plain[:limit] + ("…" if len(plain) > limit else "")


@frappe.whitelist()
def get_editor_bausteine() -> Dict[str, Any]:
	"""Alle Textbausteine für die Bausteine-Sidebar (Name = Insert-Key über
	{{ baustein("Name") }}, da autoname = title)."""
	if not frappe.has_permission("Serienbrief Textbaustein", "read"):
		frappe.throw(_("Keine Berechtigung, Textbausteine zu lesen."), frappe.PermissionError)

	rows = frappe.get_all(
		"Serienbrief Textbaustein",
		fields=["name", "title", "description", "content_type", "text_content"],
		order_by="title asc",
	)
	items = []
	for r in rows:
		doc = frappe.get_cached_doc("Serienbrief Textbaustein", r.name)
		tags = [
			tag.strip()
			for tag in cstr(doc.get("_user_tags") or "").split(",")
			if tag.strip()
		]
		inputs = [
			{
				"name": v.variable,
				"label": v.label or v.variable,
				"type": v.variable_type,
				"reference_doctype": getattr(v, "reference_doctype", None),
				"desc": v.beschreibung,
			}
			for v in (doc.get("variables") or [])
			if getattr(v, "variable", None)
		]
		outputs = [
			{
				"name": o.output_name,
				"label": o.label or o.output_name,
				"type": o.output_type,
				"reference_doctype": getattr(o, "reference_doctype", None),
				"desc": o.beschreibung,
			}
			for o in (doc.get("outputs") or [])
			if getattr(o, "output_name", None)
		]
		standardpfade = [
			{"startobjekt": s.startobjekt, "mappings": _parse_path_mapping(s.pfad_zuordnung)}
			for s in (doc.get("standardpfade") or [])
			if getattr(s, "startobjekt", None)
		]
		items.append(
			{
				"name": r.name,
				"title": r.title or r.name,
				"description": r.description or "",
				"preview": _baustein_preview(r.text_content),
				"tags": tags,
				"inputs": inputs,
				"outputs": outputs,
				"standardpfade": standardpfade,
			}
		)
	return {"items": items}


# Präfix → Sidebar-Icon (Icon.jsx-Namen); Default "tag".
_PLACEHOLDER_ICONS = {
	"objekt": "user",
	"person": "user",
	"kontakt": "user",
	"adresse": "map-pin",
	"betrag": "euro",
	"datum": "calendar",
	"konto": "credit-card",
}


# Platzhalter-Baum (Parität zum alten Formular-Picker in serienbrief_vorlage.js).
# Feldtypen ohne Platzhalter-Wert bzw. Link-Ziele, in die nicht verzweigt wird.
_TREE_SKIP_TYPES = {
	"Table",
	"Table MultiSelect",
	"Section Break",
	"Column Break",
	"Tab Break",
	"Fold",
	"Button",
	"HTML",
	"Image",
	"Attach",
	"Attach Image",
}
_TREE_SKIP_LINK_TARGETS = {
	"DocType",
	"DocField",
	"DocPerm",
	"DocType Action",
	"DocType Link",
	"DocType State",
	"DocType Layout",
	"DocType Layout Field",
}


def _ph(path: str) -> str:
	return f"{{{{$ {path} $}}}}"


def _safe_meta(doctype: str):
	try:
		return frappe.get_meta(doctype)
	except Exception:
		return None


def _build_child_table_nodes(base_key: str, child_dt: str) -> List[Dict[str, Any]]:
	"""Felder eines Child-Doctypes als Blatt-Knoten (erstes Element, ``base_key`` endet
	auf ``[0]``). Flach (keine weitere Rekursion), damit der Baum nicht explodiert."""
	cmeta = _safe_meta(child_dt)
	if not cmeta:
		return []
	out: List[Dict[str, Any]] = [
		{"label": _("Name"), "token": _ph(f"{base_key}.name"), "type": "Name", "children": []}
	]
	for df in cmeta.fields:
		if not getattr(df, "fieldname", None) or df.fieldtype in _TREE_SKIP_TYPES:
			continue
		out.append(
			{
				"label": df.label or df.fieldname,
				"token": _ph(f"{base_key}.{df.fieldname}"),
				"type": df.fieldtype,
				"children": [],
			}
		)
	return out


def _build_tree_nodes(base_key, base_label, meta, visited, depth, max_depth):
	"""Rekursive Feld-Knoten (Link-Felder verzweigen bis max_depth). Mirror von
	hv_vorlage_build_tree_nodes im Formular-JS."""
	nodes = []
	for df in meta.fields:
		if not getattr(df, "fieldname", None):
			continue
		label = df.label or df.fieldname
		# Child-Tabelle: aufklappbarer „[erstes]"-Knoten (flach).
		if df.fieldtype in ("Table", "Table MultiSelect") and df.options:
			child_nodes = _build_child_table_nodes(f"{base_key}.{df.fieldname}[0]", df.options)
			if child_nodes:
				nodes.append(
					{"label": f"{label} → {df.options}", "token": "", "type": "Tabelle",
					 "children": child_nodes}
				)
			continue
		if df.fieldtype in _TREE_SKIP_TYPES:
			continue
		# Aufklappbarer Link -> EIN Knoten (eigener Klick fügt .name ein), kein Blatt-Duplikat.
		if (
			df.fieldtype == "Link"
			and df.options
			and df.options not in _TREE_SKIP_LINK_TARGETS
			and df.options not in visited
			and depth < max_depth
		):
			target_meta = _safe_meta(df.options)
			if target_meta:
				target_key = f"{base_key}.{df.fieldname}"
				child_nodes = _build_tree_nodes(
					target_key, df.options, target_meta, visited | {df.options}, depth + 1, max_depth
				)
				if child_nodes:
					nodes.append(
						{"label": f"{label} → {df.options}", "token": _ph(f"{target_key}.name"),
						 "type": "Link", "children": child_nodes}
					)
					continue
		nodes.append(
			{"label": f"{base_label}: {label}", "token": _ph(f"{base_key}.{df.fieldname}"),
			 "type": df.fieldtype, "children": []}
		)
	return nodes


def _build_iteration_tree(dt):
	"""Baum für das Iterationsobjekt (Root = ``objekt``). Mirror von
	hv_vorlage_build_iteration_tree. Pro Doctype gecached (Tiefe-2-Rekursion ist
	teuer), Invalidierung über bench clear-cache."""
	cache = frappe.cache()
	cache_key = f"hv_editor_ph_tree:{dt}"
	cached = cache.get_value(cache_key)
	if cached:
		try:
			return json.loads(cached)
		except Exception:
			pass

	meta = _safe_meta(dt)
	if not meta:
		return []
	nodes = [{"label": _("Name"), "token": _ph("objekt.name"), "type": "Name", "children": []}]
	for df in meta.fields:
		if not getattr(df, "fieldname", None):
			continue
		label = df.label or df.fieldname
		# Child-Tabellen: aufklappbarer Knoten, dessen Felder das erste Element ansprechen
		# (objekt.feld[0].kindfeld). Der Tabellen-Knoten selbst ist kein Wert (kein Token).
		if df.fieldtype in ("Table", "Table MultiSelect") and df.options:
			child_nodes = _build_child_table_nodes(f"objekt.{df.fieldname}[0]", df.options)
			if child_nodes:
				nodes.append(
					{
						"label": f"{label} → {df.options}",
						"token": "",
						"type": "Tabelle",
						"children": child_nodes,
					}
				)
			continue
		if df.fieldtype in _TREE_SKIP_TYPES:
			continue
		# Aufklappbarer Link -> EIN Knoten (eigener Klick fügt .name ein), kein Blatt-Duplikat.
		if df.fieldtype == "Link" and df.options and df.options not in _TREE_SKIP_LINK_TARGETS:
			target_meta = _safe_meta(df.options)
			if target_meta:
				child_nodes = _build_tree_nodes(
					f"objekt.{df.fieldname}", df.options, target_meta, {df.options}, 0, 2
				)
				if child_nodes:
					nodes.append(
						{"label": f"{label} → {df.options}", "token": _ph(f"objekt.{df.fieldname}.name"),
						 "type": "Link", "children": child_nodes}
					)
					continue
		nodes.append(
			{"label": label, "token": _ph(f"objekt.{df.fieldname}"), "type": df.fieldtype, "children": []}
		)

	try:
		cache.set_value(cache_key, json.dumps(nodes))
	except Exception:
		pass
	return nodes


_PLACEHOLDER_GROUP_ORDER = {"Allgemein": 10, "Vorlagen-Variablen": 20, "Grunddaten": 90, "Weitere Felder": 900}


def _clean_placeholder_path(value: str | None) -> str:
	path = cstr(value or "").strip()
	path = re.sub(r"^\{\{\s*\$?\s*", "", path)
	path = re.sub(r"\s*\$?\s*\}\}$", "", path)
	return path.strip()


def _load_placeholder_profile(doctype: str) -> Dict[str, Any]:
	"""Lädt nur die zentrale Mail-Merge-Konfiguration. Die fachlichen DocTypes
	werden absichtlich nicht um UI-Felder oder Platzhalter-Metadaten erweitert."""
	profile: Dict[str, Any] = {
		"name": "",
		"direkte_felder_standard": True,
		"nicht_konfigurierte_pfade": "Erweitert",
		"rules": [],
	}
	if not doctype or not frappe.db.exists("DocType", "Serienbrief Platzhalterprofil"):
		return profile
	profile_name = frappe.db.exists("Serienbrief Platzhalterprofil", doctype)
	if not profile_name:
		return profile

	doc = frappe.get_doc("Serienbrief Platzhalterprofil", profile_name)
	profile.update(
		{
			"name": doc.name,
			"direkte_felder_standard": bool(cint(doc.direkte_felder_standard)),
			"nicht_konfigurierte_pfade": doc.nicht_konfigurierte_pfade or "Erweitert",
		}
	)
	for row in doc.get("regeln") or []:
		pattern = _clean_placeholder_path(row.pfadmuster)
		if not pattern:
			continue
		profile["rules"].append(
			{
				"pattern": pattern,
				"visibility": row.sichtbarkeit or "Standard",
				"group": cstr(row.gruppe or "").strip(),
				"label": cstr(row.bezeichnung or "").strip(),
				"description": cstr(row.beschreibung or "").strip(),
				"sort": cint(row.sortierung) or 100,
			}
		)
	return profile


def _matching_placeholder_rule(path: str, rules: List[Dict[str, Any]]) -> Dict[str, Any] | None:
	if not path:
		return None
	needle = path.casefold()
	matches = []
	for rule in rules:
		pattern = cstr(rule.get("pattern") or "").casefold()
		if not pattern or not fnmatchcase(needle, pattern):
			continue
		exact = "*" not in pattern and "?" not in pattern
		specificity = len(pattern.replace("*", "").replace("?", ""))
		matches.append(((1 if exact else 0, specificity), rule))
	return max(matches, key=lambda item: item[0])[1] if matches else None


def _automatic_placeholder_group(path: str, label: str, fallback: str) -> str:
	return fallback or "Weitere Felder"


def _placeholder_node_policy(
	node: Dict[str, Any], source_key: str, source_label: str, depth: int, profile: Dict[str, Any]
) -> Dict[str, Any]:
	path = _clean_placeholder_path(node.get("token"))
	rule = _matching_placeholder_rule(path, profile.get("rules") or [])
	if rule:
		visibility = rule.get("visibility") or "Standard"
	else:
		always_standard = source_key in {"allgemein", "variablen"}
		direct_object_field = source_key == "objekt" and depth == 0 and profile["direkte_felder_standard"]
		required_reference = source_key.startswith("ref_") and depth == 0
		visibility = (
			"Standard"
			if always_standard or direct_object_field or required_reference
			else profile.get("nicht_konfigurierte_pfade") or "Erweitert"
		)

	fallback_group = (
		"Allgemein"
		if source_key == "allgemein"
		else "Vorlagen-Variablen"
		if source_key == "variablen"
		else source_label
		if source_key.startswith("ref_")
		else "Grunddaten"
	)
	return {
		"path": path,
		"visibility": visibility,
		"group": (rule or {}).get("group") or _automatic_placeholder_group(path, node.get("label") or "", fallback_group),
		"label": (rule or {}).get("label") or node.get("label") or path,
		"description": (rule or {}).get("description") or "",
		"sort": (rule or {}).get("sort") or 100,
	}


def _filter_placeholder_node(
	node: Dict[str, Any], source_key: str, source_label: str, depth: int,
	profile: Dict[str, Any], visibility: str,
) -> Dict[str, Any] | None:
	policy = _placeholder_node_policy(node, source_key, source_label, depth, profile)
	children = []
	for child in node.get("children") or []:
		filtered = _filter_placeholder_node(child, source_key, source_label, depth + 1, profile, visibility)
		if filtered:
			children.append(filtered)
	children.sort(key=lambda item: (cint(item.get("sort_order")) or 100, cstr(item.get("label")).casefold()))

	visible = (
		policy["visibility"] in {"Standard", "Erweitert"}
		if visibility == "Alle"
		else policy["visibility"] == visibility
	)
	token = node.get("token") if visible else ""
	if not token and not children:
		return None
	return {
		"label": policy["label"] if token else node.get("label") or "",
		"token": token,
		"type": node.get("type") or "",
		"children": children,
		"description": policy["description"] if token else "",
		"sort_order": policy["sort"],
	}


def _count_placeholder_visibility(groups: List[Dict[str, Any]], profile: Dict[str, Any]) -> Dict[str, int]:
	counts = {"Standard": 0, "Erweitert": 0, "Deaktiviert": 0}

	def walk(nodes, source_key, source_label, depth=0):
		for node in nodes or []:
			if node.get("token"):
				policy = _placeholder_node_policy(node, source_key, source_label, depth, profile)
				key = policy["visibility"] if policy["visibility"] in counts else "Erweitert"
				counts[key] += 1
			walk(node.get("children"), source_key, source_label, depth + 1)

	for group in groups:
		walk(group.get("tree"), group.get("key") or "", group.get("label") or "")
	return counts


def _group_placeholder_tree(
	groups: List[Dict[str, Any]], profile: Dict[str, Any], visibility: str
) -> List[Dict[str, Any]]:
	result: Dict[str, Dict[str, Any]] = {}
	for source in groups:
		source_key = source.get("key") or ""
		source_label = source.get("label") or ""
		for node in source.get("tree") or []:
			filtered = _filter_placeholder_node(node, source_key, source_label, 0, profile, visibility)
			if not filtered:
				continue
			policy = _placeholder_node_policy(node, source_key, source_label, 0, profile)
			group_label = policy["group"]
			entry = result.setdefault(
				group_label,
				{
					"key": frappe.scrub(group_label),
					"label": group_label,
					"icon": source.get("icon") or "tag",
					"tree": [],
				},
			)
			entry["tree"].append(filtered)

	for entry in result.values():
		entry["tree"].sort(
			key=lambda item: (cint(item.get("sort_order")) or 100, cstr(item.get("label")).casefold())
		)
	return sorted(
		result.values(),
		key=lambda entry: (_PLACEHOLDER_GROUP_ORDER.get(entry["label"], 500), entry["label"].casefold()),
	)


@frappe.whitelist()
def get_editor_placeholder_tree(name: str | None = None, mode: str | None = None) -> Dict[str, Any]:
	"""Voller Platzhalter-Baum wie im alten Formular-Picker: Gruppen Allgemein,
	Vorlagen-Variablen, Iterationsobjekt (rekursiver Feld-Baum) und Referenz
	(aus den Vorlagen-/Baustein-Anforderungen)."""
	if not frappe.has_permission("Serienbrief Vorlage", "read"):
		frappe.throw(_("Keine Berechtigung, Serienbrief Vorlagen zu lesen."), frappe.PermissionError)

	doc = None
	template_name = (name or "").strip()
	if template_name and frappe.db.exists("Serienbrief Vorlage", template_name):
		doc = frappe.get_doc("Serienbrief Vorlage", template_name)

	dt = (getattr(doc, "haupt_verteil_objekt", None) or "").strip() if doc else ""

	groups: List[Dict[str, Any]] = [
		{
			"key": "allgemein",
			"label": _("Allgemein"),
			"icon": "calendar",
			"tree": [
				{"label": _("Datum (formatiert)"), "token": "{{ datum }}", "type": "", "children": []},
				{"label": _("Datum (ISO)"), "token": "{{ datum_iso }}", "type": "", "children": []},
			],
		}
	]

	# Vorlagen-Variablen
	if doc:
		var_nodes = [
			{"label": v.label or v.variable, "token": f"{{{{ {frappe.scrub(v.variable)} }}}}",
			 "type": v.variable_type or "", "children": []}
			for v in (doc.variables or [])
			if getattr(v, "variable", None)
		]
		if var_nodes:
			groups.append(
				{"key": "variablen", "label": _("Vorlagen-Variablen"), "icon": "tag", "tree": var_nodes}
			)

	# Iterationsobjekt (objekt)
	if dt and frappe.db.exists("DocType", dt):
		tree = _build_iteration_tree(dt)
		if tree:
			groups.append(
				{"key": "objekt", "label": f"{_('Iterationsobjekt')}: {dt}", "icon": "user", "tree": tree}
			)

	# Referenz-Felder aus Anforderungen (Bausteine/Vorlage)
	if doc:
		try:
			from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
				get_template_requirements,
			)

			requirements = get_template_requirements(template=doc.name) or {}
		except Exception:
			requirements = {}
		refs = [*(requirements.get("required_fields") or []), *(requirements.get("auto_fields") or [])]
		seen = set()
		for ref in refs:
			ref_dt = str((ref or {}).get("doctype") or "").strip()
			fieldname = str((ref or {}).get("fieldname") or "").strip()
			if not ref_dt or not fieldname:
				continue
			is_list = bool((ref or {}).get("is_list"))
			signature = f"{fieldname}::{ref_dt}::{'list' if is_list else 'single'}"
			if signature in seen or not frappe.db.exists("DocType", ref_dt):
				continue
			seen.add(signature)
			ref_meta = _safe_meta(ref_dt)
			if not ref_meta:
				continue
			tree_key = f"{fieldname}[0]" if is_list else fieldname
			ref_tree = _build_tree_nodes(tree_key, ref_dt, ref_meta, {ref_dt}, 0, 2)
			if not ref_tree:
				continue
			groups.append(
				{
					"key": f"ref_{signature}",
					"label": f"{_('Referenz')}: {(ref or {}).get('label') or fieldname} ({ref_dt})",
					"icon": "tag",
					"tree": ref_tree,
				}
			)

	profile = _load_placeholder_profile(dt)
	counts = _count_placeholder_visibility(groups, profile)
	selected_mode = "Alle" if cstr(mode).strip().casefold() == "advanced" else "Standard"
	return {
		"groups": _group_placeholder_tree(groups, profile, selected_mode),
		"doctype": dt,
		"mode": "advanced" if selected_mode == "Alle" else "standard",
		"standard_count": counts["Standard"],
		"advanced_count": counts["Standard"] + counts["Erweitert"],
		"disabled_count": counts["Deaktiviert"],
		"profile": profile.get("name") or "",
	}


@frappe.whitelist()
def get_editor_recipients(
	doctype: str | None = None, query: str | None = None, limit: int = 25
) -> Dict[str, Any]:
	"""Echte Zielobjekte für den Vorschau-Picker."""
	dt = (doctype or "").strip()
	if not frappe.db.exists("DocType", dt):
		return {"items": [], "doctype": dt}
	if not frappe.has_permission(dt, "read"):
		frappe.throw(_("Keine Berechtigung, {0} zu lesen.").format(dt), frappe.PermissionError)

	meta = frappe.get_meta(dt)
	title_field = meta.get_title_field()
	fields = ["name"]
	if title_field and title_field != "name":
		fields.append(title_field)

	q = (query or "").strip()
	or_filters = None
	if q:
		or_filters = [["name", "like", f"%{q}%"]]
		if title_field and title_field != "name":
			or_filters.append([title_field, "like", f"%{q}%"])

	rows = frappe.get_list(
		dt,
		fields=fields,
		or_filters=or_filters,
		limit=cint(limit) or 25,
		order_by="modified desc",
	)
	items = []
	for r in rows:
		label = r.get(title_field) if title_field and title_field != "name" else None
		items.append({"id": r["name"], "label": label or r["name"]})
	return {"items": items, "doctype": dt}


# ---------------------------------------------------------------------------
# Serienbrief Browser (React) — Backend
#
# Eigenstaendige React-UI unter page/serienbrief_browser/, eingebettet per iframe
# + postMessage-Bridge (analog Editor). Diese Methoden liefern die Browser-Daten
# und die leichten Mutationen (Favorit, Verschieben, Ordner anlegen). Kopieren/
# Loeschen/Suche/PDF-Vorschau nutzen die bestehenden Editor-Methoden
# (copy_serienbrief_vorlage, delete_serienbrief_vorlage, search_serienbrief_vorlagen,
# get_editor_recipients, render_template_preview_pdf) unveraendert weiter.
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_browser_data() -> Dict[str, Any]:
	"""Ordnerbaum (Kategorie) + alle Vorlagen mit Metadaten fuer den Browser."""
	if not frappe.has_permission("Serienbrief Vorlage", "read"):
		frappe.throw(_("Keine Berechtigung, Serienbrief Vorlagen zu lesen."), frappe.PermissionError)

	# --- Ordner (Kategorie-Baum, nach Nested-Set sortiert) -----------------
	has_color = frappe.get_meta("Serienbrief Kategorie").has_field("color")
	cat_fields = ["name", "title", "parent_serienbrief_kategorie", "is_group"]
	if has_color:
		cat_fields.append("color")
	categories = frappe.get_all("Serienbrief Kategorie", fields=cat_fields, order_by="lft asc")

	# --- Vorlagen ----------------------------------------------------------
	# get_list (nicht get_all): respektiert User Permissions, Sharing und Permission-
	# Query-Conditions — der Browser gibt content/Metadaten ALLER gelisteten Vorlagen
	# auf einmal aus, daher hier zwingend berechtigungsgefiltert. limit_page_length=0
	# hebt das Default-Limit von 20 auf (alle erlaubten Vorlagen).
	templates = frappe.get_list(
		"Serienbrief Vorlage",
		filters={"docstatus": ["<", 2]},
		fields=[
			"name", "title", "kategorie", "modified", "modified_by",
			"favorite", "haupt_verteil_objekt", "description", "content",
		],
		order_by="title asc",
		limit_page_length=0,
	)

	# Bausteine je Vorlage (Titel) — ein Query, idx-sortiert.
	bausteine_by_template: Dict[str, List[str]] = {}
	for row in frappe.db.sql(
		"""
		select vb.parent as template, coalesce(block.title, block.name) as title
		from `tabSerienbrief Vorlagenbaustein` vb
		join `tabSerienbrief Textbaustein` block on block.name = vb.baustein
		order by vb.idx asc
		""",
		as_dict=True,
	):
		bausteine_by_template.setdefault(row.template, []).append(row.title)

	# Variablen-Anzahl je Vorlage.
	var_counts: Dict[str, int] = {}
	for row in frappe.db.sql(
		"select parent as template, count(*) as n from `tabSerienbrief Vorlage Variable` group by parent",
		as_dict=True,
	):
		var_counts[row.template] = row.n

	# Zuletzt verwendet: juengstes Durchlauf-Datum je Vorlage (ein Aggregat-Query).
	last_used: Dict[str, Any] = {}
	for row in frappe.db.sql(
		"select vorlage, max(date) as last from `tabSerienbrief Durchlauf` where vorlage is not null group by vorlage",
		as_dict=True,
	):
		last_used[row.vorlage] = row.last

	out_templates: List[Dict[str, Any]] = []
	folder_counts: Dict[str, int] = {}
	for t in templates:
		folder_counts[t.kategorie or ""] = folder_counts.get(t.kategorie or "", 0) + 1
		bausteine = bausteine_by_template.get(t.name, [])
		lu = last_used.get(t.name)
		out_templates.append(
			{
				"id": t.name,
				"title": t.title,
				"folder": t.kategorie or "",
				"modified": t.modified.isoformat() if t.modified else None,
				"modified_by": t.modified_by,
				"favorite": bool(t.favorite),
				"haupt_verteil_objekt": t.haupt_verteil_objekt or "",
				"description": t.description or "",
				# Klartext fuer die client-seitige Volltextsuche/Snippets.
				"content": strip_html_tags(t.content or ""),
				"bausteine": bausteine,
				"variables": var_counts.get(t.name, 0),
				"last_used": lu.isoformat() if hasattr(lu, "isoformat") else (lu or None),
				# Nur fuer Vorlagen mit Bausteinen berechnen (spart Doc-Loads).
				"missing_paths": _count_missing_paths(t.name) if bausteine else 0,
			}
		)

	folders = [
		{
			"id": c.name,
			"title": c.title or c.name,
			"parent": c.parent_serienbrief_kategorie or None,
			"is_group": bool(c.is_group),
			"color": (c.get("color") if has_color else None) or None,
			"count": folder_counts.get(c.name, 0),
		}
		for c in categories
	]

	return {
		"folders": folders,
		"templates": out_templates,
		"uncategorized": folder_counts.get("", 0),
		"total": len(out_templates),
	}


def _count_missing_paths(template_name: str) -> int:
	"""Anzahl Baustein-Eingaben ohne aufgeloesten Pfad fuer diese Vorlage —
	Wiederverwendung der Durchlauf-Requirements-Logik (lazy import gegen Zirkel)."""
	try:
		from mail_merge.mail_merge.doctype.serienbrief_durchlauf.serienbrief_durchlauf import (
			_collect_block_input_requirements,
		)

		doc = frappe.get_doc("Serienbrief Vorlage", template_name)
		base = doc.get("haupt_verteil_objekt")
		if not base:
			return 0
		blocks = _collect_block_input_requirements(doc, base)
		return sum(1 for b in blocks for r in b.get("requirements", []) if not r.get("path"))
	except Exception:
		return 0


@frappe.whitelist()
def set_template_favorite(template: str | None = None, favorite: int | str | bool = 0) -> Dict[str, Any]:
	"""Favorit-Flag einer Vorlage setzen/loeschen."""
	name = (template or "").strip()
	if not name:
		frappe.throw(_("Bitte wählen Sie eine Vorlage."))
	if not frappe.has_permission("Serienbrief Vorlage", "write", doc=name):
		frappe.throw(_("Keine Berechtigung, die Vorlage zu ändern."), frappe.PermissionError)
	value = 1 if cint(favorite) else 0
	frappe.db.set_value("Serienbrief Vorlage", name, "favorite", value)
	return {"name": name, "favorite": bool(value)}


@frappe.whitelist()
def move_templates_to_kategorie(
	templates: str | list | None = None, kategorie: str | None = None
) -> Dict[str, Any]:
	"""Eine oder mehrere Vorlagen in einen anderen Ordner (Kategorie) verschieben."""
	target = (kategorie or "").strip()
	if not target or not frappe.db.exists("Serienbrief Kategorie", target):
		frappe.throw(_("Bitte wählen Sie einen gültigen Ziel-Ordner."))

	names = templates
	if isinstance(names, str):
		names = json.loads(names or "[]")
	if not names:
		frappe.throw(_("Bitte wählen Sie mindestens eine Vorlage."))

	moved: List[str] = []
	for name in names:
		if not frappe.has_permission("Serienbrief Vorlage", "write", doc=name):
			frappe.throw(_("Keine Berechtigung, eine der Vorlagen zu ändern."), frappe.PermissionError)
		frappe.db.set_value("Serienbrief Vorlage", name, "kategorie", target)
		moved.append(name)
	return {"moved": moved, "kategorie": target}


@frappe.whitelist()
def create_kategorie(
	title: str | None = None, parent: str | None = None, color: str | None = None
) -> Dict[str, Any]:
	"""Neuen Ordner (Serienbrief Kategorie) anlegen, optional unter einem Eltern-Ordner."""
	folder_title = (title or "").strip()
	if not folder_title:
		frappe.throw(_("Bitte gib einen Ordnernamen ein."))
	if not frappe.has_permission("Serienbrief Kategorie", "create"):
		frappe.throw(_("Keine Berechtigung, einen Ordner anzulegen."), frappe.PermissionError)

	doc = frappe.new_doc("Serienbrief Kategorie")
	doc.title = folder_title
	parent_name = (parent or "").strip()
	if parent_name:
		doc.parent_serienbrief_kategorie = parent_name
		# Eltern als Gruppe markieren, damit der Baum konsistent bleibt.
		if not frappe.db.get_value("Serienbrief Kategorie", parent_name, "is_group"):
			frappe.db.set_value("Serienbrief Kategorie", parent_name, "is_group", 1)
	if color and frappe.get_meta("Serienbrief Kategorie").has_field("color"):
		doc.color = color
	try:
		doc.insert()
	except DuplicateEntryError:
		frappe.throw(_("Ein Ordner mit diesem Namen existiert bereits."))
	return {"id": doc.name, "title": doc.title, "parent": parent_name or None, "color": color or None}


# --- Vorgerendertes Preview-PDF (Cache) ---------------------------------------
#
# Der Vorlagen-Browser zeigt eine Split-Preview-PDF (Beispielwerte) jeder
# Vorlage. Live rendern via Chrome-PDF dauert pro Klick ~1-3 s. Stattdessen
# wird das PDF beim Save der Vorlage als Background-Job gerendert und in
# ``preview_pdf_file`` abgelegt; die Browser-API liefert es direkt aus.
#
# Invalidiert nur bei explizitem on_update der Vorlage (nicht bei Änderungen
# referenzierter Bausteine — bewusst, sonst wird Cache-Logik komplex).

_PREVIEW_FILE_PREFIX = "vorlage-preview-cache-"


def _delete_existing_preview_files(vorlage_name: str) -> None:
	"""Räumt alte gecachte Preview-PDFs der Vorlage weg, bevor ein neues
	geschrieben wird. Defensiv — fehlende Files / Permission-Fehler werden
	geloggt aber nicht propagiert."""
	for row in frappe.get_all(
		"File",
		filters={
			"attached_to_doctype": "Serienbrief Vorlage",
			"attached_to_name": vorlage_name,
			"file_name": ["like", f"{_PREVIEW_FILE_PREFIX}%"],
		},
		pluck="name",
	):
		try:
			frappe.delete_doc("File", row, force=1, ignore_permissions=True)
		except Exception:
			frappe.log_error(
				frappe.get_traceback(),
				f"regenerate_preview_pdf: alte Preview-File {row!r} konnte nicht entfernt werden.",
			)


def regenerate_preview_pdf(vorlage_name: str) -> str | None:
	"""Background-Job: rendert Split-Preview-PDF der Vorlage und speichert sie
	als File-Attachment am Doc. Setzt ``preview_pdf_file`` auf die neue URL.
	Idempotent — alte Cache-Files derselben Vorlage werden vorher gelöscht.

	Stale-Check: ``modified`` wird beim Job-Start gemerkt und vor dem Cache-
	Write neu gegen die DB geprüft. Wenn die Vorlage zwischenzeitlich erneut
	gespeichert wurde, verwirft der Job sein Ergebnis und re-enqueued sich
	selbst — sonst würde ein parallel laufender Job mit altem Stand den
	frisch invalidierten Cache wieder mit veralteten Daten füllen.

	Gibt die file_url zurück (oder None bei Render-Fehler / Stale-Abbruch —
	der Fehler wird geloggt, der Job läuft beim nächsten Save erneut)."""
	if not frappe.db.exists("Serienbrief Vorlage", vorlage_name):
		return None
	start_modified = frappe.db.get_value("Serienbrief Vorlage", vorlage_name, "modified")
	try:
		result = render_template_preview_pdf(
			template=vorlage_name,
			split_preview=True,
			_skip_cache=True,  # niemals den Cache als Quelle für den Cache nehmen
		)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"regenerate_preview_pdf: Render für Vorlage {vorlage_name!r} fehlgeschlagen.",
		)
		return None

	pdf_b64 = result.get("pdf_base64")
	if not pdf_b64:
		return None
	try:
		pdf_bytes = base64.b64decode(pdf_b64)
	except Exception:
		return None

	# Stale-Check: hat die Vorlage seit Job-Start einen weiteren Save bekommen?
	# Dann ist unser Render-Ergebnis veraltet — verwerfen und re-enqueuen.
	# job_id + deduplicate=True ist zu diesem Zeitpunkt durch den abschliessenden
	# Job1 wieder frei (Frappe loescht den eigenen Job aus dem Registry beim
	# finish). deduplicate=True ist notwendig — job_id allein dedupliziert in
	# Frappe v15 NICHT (siehe background_jobs.py).
	current_modified = frappe.db.get_value("Serienbrief Vorlage", vorlage_name, "modified")
	if current_modified and start_modified and current_modified != start_modified:
		try:
			frappe.enqueue(
				"mail_merge.mail_merge.doctype.serienbrief_vorlage.serienbrief_vorlage.regenerate_preview_pdf",
				queue="short",
				timeout=120,
				job_id=f"sb-preview-{vorlage_name}",
				deduplicate=True,
				vorlage_name=vorlage_name,
			)
		except Exception:
			frappe.log_error(
				frappe.get_traceback(),
				f"regenerate_preview_pdf: Re-Enqueue nach Stale-Check für {vorlage_name!r} fehlgeschlagen.",
			)
		return None

	_delete_existing_preview_files(vorlage_name)

	scrubbed = frappe.scrub(vorlage_name) or "vorlage"
	file_name = f"{_PREVIEW_FILE_PREFIX}{scrubbed}.pdf"
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"is_private": 0,
			"content": pdf_bytes,
			"attached_to_doctype": "Serienbrief Vorlage",
			"attached_to_name": vorlage_name,
		}
	).insert(ignore_permissions=True)

	frappe.db.set_value(
		"Serienbrief Vorlage", vorlage_name, "preview_pdf_file",
		file_doc.file_url, update_modified=False,
	)
	return file_doc.file_url


def enqueue_preview_regeneration(doc, method=None) -> None:
	"""on_update-Hook: invalidiert den alten Cache **sofort** (sonst zeigt
	der Browser bis zum Job-Ende den alten Stand, und bei Render-Fehler
	dauerhaft) und enqueued den neuen Render nach Commit. Zwischen Save und
	Job-Fertig fällt die Vorschau auf Live-Render zurück.

	job_id + deduplicate=True dedupliziert mehrere schnelle Saves zu einem Job
	(deduplicate ist in Frappe v15 explizit noetig, job_id allein dedupliziert
	nicht). Der Stale-Check in regenerate_preview_pdf verhindert zusaetzlich,
	dass ein noch laufender Job mit altem Stand den neuen Cache ueberschreibt."""
	vorlage_name = cstr(getattr(doc, "name", "") or "").strip()
	if not vorlage_name:
		return
	# Sofort-Invalidierung: Cache-Referenz leeren, das File selbst räumt
	# regenerate_preview_pdf beim nächsten Lauf auf (oder bleibt orphan bis
	# zum nächsten Save — kein Schaden, nur Disk-Bytes).
	try:
		frappe.db.set_value(
			"Serienbrief Vorlage", vorlage_name, "preview_pdf_file", "",
			update_modified=False,
		)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"enqueue_preview_regeneration: Cache-Invalidierung für {vorlage_name!r} fehlgeschlagen.",
		)
	try:
		frappe.enqueue(
			"mail_merge.mail_merge.doctype.serienbrief_vorlage.serienbrief_vorlage.regenerate_preview_pdf",
			queue="short",
			timeout=120,
			enqueue_after_commit=True,
			job_id=f"sb-preview-{vorlage_name}",
			deduplicate=True,
			vorlage_name=vorlage_name,
		)
	except Exception:
		# Job-Enqueue darf den Save niemals zum Scheitern bringen.
		frappe.log_error(
			frappe.get_traceback(),
			f"enqueue_preview_regeneration: enqueue für {vorlage_name!r} fehlgeschlagen.",
		)
