import json

import frappe
from frappe.tests import IntegrationTestCase


LOOP = "<table><tbody>{% for item in rows %}<tr><td><strong>{{ item }}</strong></td></tr>{% endfor %}</tbody></table>"
CONDITION = LOOP.replace("for item in rows", "if show").replace("endfor", "endif")


class TestTableRows(IntegrationTestCase):
	def documents(self, source):
		title = frappe.generate_hash(length=10)
		category = frappe.get_doc({"doctype": "Serienbrief Kategorie", "title": title}).insert()
		for kind, field, version in (
			("Vorlage", "content", "Vorlagenversion"),
			("Textbaustein", "text_content", "Textbausteinversion"),
		):
			doc = frappe.get_doc({
				"doctype": "Serienbrief " + kind,
				"title": title,
				"kategorie": category.name,
				"content_type": "Textbaustein (Rich Text)",
				field: source,
			}).insert()
			yield doc, field, "Serienbrief " + version, {kind.lower(): doc.name}

	def snapshots(self, version, filters, field):
		return [
			json.loads(raw)[field] for raw in frappe.get_all(
				version, filters=filters, pluck="snapshot", order_by="version_number asc"
			)
		]

	def test_round_trip_and_history(self):
		source = LOOP.replace("<td>", '<td onclick="alert(1)">')
		for doc, field, version, filters in self.documents(source):
			doc.reload()
			self.assertEqual(doc.get(field), LOOP)
			doc.save()
			doc.reload()
			self.assertEqual(doc.get(field), LOOP)
			updated = "<p><em>Title</em></p>" + LOOP
			doc.set(field, updated)
			doc.save()
			doc.reload()
			self.assertEqual(doc.get(field), updated)
			self.assertEqual(self.snapshots(version, filters, field), [LOOP, updated])
			for rows in ([], ["Alpha", "Beta"]):
				html = frappe.render_template(doc.get(field), {"rows": rows})
				self.assertEqual(html.count("<tr>"), len(rows))
				for value in rows:
					self.assertIn(f"<strong>{value}</strong>", html)

	def test_unsafe_changes_leave_document_and_history_intact(self):
		for doc, field, version, filters in self.documents(LOOP):
			for source in (
				CONDITION,
				"{% for item in rows %}{% endfor %}<table><tbody><tr><td>{{ item }}</td></tr></tbody></table>",
				LOOP.replace("</tr>", "</tr><tr><td>More</td></tr>"),
				LOOP.replace("in rows", 'in rows <img src=x onerror="alert(1)">'),
				LOOP.replace("{% endfor %}", ""),
				LOOP.replace("<tbody>", "<tbody><tr><td>Header</th></tr>"),
				CONDITION.replace("<tbody>", "<tbody><tr><th>Header</tr>"),
			):
				doc.reload()
				doc.set(field, source)
				with self.assertRaisesRegex(frappe.ValidationError, r"HTML \+ Jinja"):
					doc.save()
				self.assertEqual(doc.get(field), source)
				doc.reload()
				self.assertEqual(doc.get(field), LOOP)
				self.assertEqual(self.snapshots(version, filters, field), [LOOP])

	def test_conditions_around_table_and_in_cells(self):
		source = "{% if show %}<table><tbody><tr><td>{% if ok %}{{ value }}{% endif %}</td></tr></tbody></table>{% endif %}"
		for doc, field, *_ in self.documents(source):
			doc.reload()
			self.assertEqual(doc.get(field), source)

	def test_html_source_is_independent_of_rich_text(self):
		for doc, field, *_ in self.documents(LOOP):
			doc.content_type = "HTML + Jinja"
			doc.html_content = CONDITION
			doc.save()
			doc.reload()
			self.assertEqual(doc.html_content, CONDITION)
			self.assertEqual(frappe.render_template(doc.html_content, {"show": False}).count("<tr>"), 0)
			self.assertEqual(frappe.render_template(doc.html_content, {"show": True, "item": "A"}).count("<tr>"), 1)

	def test_guest_cannot_save(self):
		for doc, field, *_ in self.documents(LOOP):
			user = frappe.session.user
			try:
				frappe.set_user("Guest")
				doc.set(field, "<p>Change</p>" + LOOP)
				with self.assertRaises(frappe.PermissionError):
					doc.save()
			finally:
				frappe.set_user(user)
			doc.reload()
			self.assertEqual(doc.get(field), LOOP)

	def test_formatted_editor_rows(self):
		source = (
			"<table><thead><tr><th>Title</th></tr></thead><tbody>\n"
			"{% for item in doc.rows %}\n"
			'<tr><td style="text-align: right"><p>{{ item }}</p></td></tr>\n'
			"{% endfor %}\n</tbody></table>"
		)
		for doc, field, version, filters in self.documents(source):
			doc.reload()
			clean = doc.get(field)
			self.assertRegex(clean, r"text-align:\s*right")
			self.assertIn("{% for item in doc.rows %}\n<tr>", clean)
			self.assertIn("</tr>\n{% endfor %}", clean)
			doc.save()
			doc.reload()
			self.assertEqual(doc.get(field), clean)
			self.assertEqual(self.snapshots(version, filters, field), [clean])

	def test_implicit_cell_end_before_loop(self):
		for cell in ("td", "th"):
			header = f"<tr><{cell}>Header</tr>"
			source = LOOP.replace("<tbody>", "<tbody>" + header)
			for doc, field, version, filters in self.documents(source):
				with self.subTest(cell=cell, kind=doc.doctype):
					doc.reload()
					clean = doc.get(field)
					self.assertIn("</tr>{% for item in rows %}<tr>", clean)
					self.assertIn("</tr>{% endfor %}</tbody>", clean)
					self.assertEqual(frappe.render_template(clean, {"rows": []}).count("<tr>"), 1)
					self.assertEqual(frappe.render_template(clean, {"rows": ["A", "B"]}).count("<tr>"), 3)
					doc.set(field, "<p>Change</p>" + source)
					doc.save()
					doc.reload()
					self.assertEqual(doc.get(field), "<p>Change</p>" + clean)
					self.assertEqual(self.snapshots(version, filters, field), [clean, doc.get(field)])
