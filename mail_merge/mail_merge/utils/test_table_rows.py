import json
from html import unescape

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
				LOOP.replace("</table>", ""),
				LOOP.replace("<tbody>", "<tbody><tr/>"),
				LOOP.replace("<tbody>", "<tbody><td>Missing row</td>"),
				LOOP.replace("{{ item }}", "<table></td></table>"),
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

	def test_cell_condition_in_repeated_row_survives_resave(self):
		source = (
			"<table><tbody>{% for item in rows %}<tr><td>{{ item }}"
			"{% if extra %}<br>{% endif %}</td></tr>{% endfor %}</tbody></table>"
		)
		for doc, field, version, filters in self.documents(source):
			with self.subTest(kind=doc.doctype):
				doc.reload()
				clean = doc.get(field)
				doc.save()
				doc.reload()
				self.assertEqual(doc.get(field), clean)
				self.assertEqual(self.snapshots(version, filters, field), [clean])
				for extra in (False, True):
					html = frappe.render_template(clean, {"rows": ["A", "B"], "extra": extra})
					self.assertEqual(html.count("<tr>"), 2)
					self.assertEqual(html.count("<br"), 2 if extra else 0)

				doc.set(field, "<p>Change</p>" + clean)
				doc.save()
				doc.reload()
				self.assertEqual(doc.get(field), "<p>Change</p>" + clean)

	def test_independent_blocks_are_not_displaced_row_controls(self):
		empty = "{% for item in rows %}{% endfor %}"
		for doc, field, *_ in self.documents(empty + LOOP):
			doc.reload()
			for source in (
				empty + "<p>Replace table</p>",
				LOOP,
				"{% for item in rows %}<p>{{ item }}</p>{% endfor %}",
				LOOP,
				"{% if different %}{% endif %}<p>Other</p>",
			):
				doc.set(field, source)
				doc.save()
				doc.reload()
				self.assertEqual(doc.get(field), source)

	def test_displaced_branches_leave_legacy_rows_unchanged(self):
		for doc, field, version, filters in self.documents("<p>Initial</p>"):
			for old, submitted in (
				("show", "show"),
				("show < 2", "show < 2"),
				("show &lt; 2", "show &lt; 2"),
				("show < 2", "show &lt; 2"),
				("show &lt; 2", "show < 2"),
				("show <= 2", "show &#60;= 2"),
				("show &#x3c; 2", "show < 2"),
				("show > 1", "show > 1"),
				("show >= 1", "show &gt;= 1"),
				("show == 1", "show == 1"),
				("show != 1", "show != 1"),
				("show<limit", "show&lt;limit"),
			):
				with self.subTest(kind=doc.doctype, old=old, submitted=submitted):
					legacy = (
						"<table><tbody>{% if " + old + " %}<tr><td>A</td></tr>"
						"{% else %}<tr><td>B</td></tr>{% endif %}</tbody></table>"
					)
					moved = (
						"{% if " + submitted + " %}{% else %}{% endif %}"
						"<table><tbody><tr><td>A</td></tr><tr><td>B</td></tr></tbody></table>"
					)
					self.assert_displacement_blocked(doc, field, version, filters, legacy, moved)

	def test_displaced_branches_between_cells_leave_legacy_rows_unchanged(self):
		for doc, field, version, filters in self.documents("<p>Initial</p>"):
			for cell in ("td", "th"):
				with self.subTest(kind=doc.doctype, cell=cell):
					first = f"<{cell}>A</{cell}>"
					second = f"<{cell}>B</{cell}>"
					legacy = (
						"<table><tbody><tr>{% if show %}" + first + "{% else %}" + second
						+ "{% endif %}</tr></tbody></table>"
					)
					moved = (
						"{% if show %}{% else %}{% endif %}<table><tbody><tr>"
						+ first + second + "</tr></tbody></table>"
					)
					self.assert_displacement_blocked(doc, field, version, filters, legacy, moved)

	def assert_displacement_blocked(self, doc, field, version, filters, legacy, moved):
		# Seed pre-existing source without passing it through today's editor.
		frappe.db.set_value(doc.doctype, doc.name, field, legacy)
		doc.reload()
		self.assertEqual(doc.get(field), legacy)
		modified = doc.modified
		history = self.snapshots(version, filters, field)
		doc.set(field, moved)
		with self.assertRaisesRegex(frappe.ValidationError, r"HTML \+ Jinja"):
			doc.save()
		# Template validation decodes Jinja entities before the row guard.
		self.assertEqual(doc.get(field), unescape(moved) if field == "content" else moved)
		doc.reload()
		self.assertEqual(doc.get(field), legacy)
		self.assertEqual(doc.modified, modified)
		self.assertEqual(self.snapshots(version, filters, field), history)

	def test_branches_inside_cells_remain_editable(self):
		for cell in ("td", "th"):
			source = (
				f"<table><tbody><tr><{cell}>" + "{% if show %}A{% else %}B{% endif %}"
				+ f"</{cell}></tr></tbody></table>"
			)
			for doc, field, version, filters in self.documents(source):
				with self.subTest(kind=doc.doctype, cell=cell):
					doc.reload()
					self.assertEqual(doc.get(field), source)
					updated = "<p>Change</p>" + source
					doc.set(field, updated)
					doc.save()
					doc.reload()
					self.assertEqual(doc.get(field), updated)
					self.assertEqual(self.snapshots(version, filters, field), [source, updated])
					for show, value in ((True, "A"), (False, "B")):
						html = frappe.render_template(doc.get(field), {"show": show})
						self.assertIn(f"<{cell}>{value}</{cell}>", html)

	def test_row_comparisons_inside_table_remain_blocked(self):
		for doc, field, version, filters in self.documents(LOOP):
			for expression in ("show < 2", "show &lt; 2", "show &#60; 2"):
				with self.subTest(kind=doc.doctype, expression=expression):
					doc.reload()
					doc.set(field, CONDITION.replace("if show", "if " + expression))
					with self.assertRaisesRegex(frappe.ValidationError, r"HTML \+ Jinja"):
						doc.save()
					doc.reload()
					self.assertEqual(doc.get(field), LOOP)
					self.assertEqual(self.snapshots(version, filters, field), [LOOP])

	def test_cell_comparison_uses_standard_html_sanitization(self):
		for operator in ("<", "&lt;"):
			source = LOOP.replace(
				"<td><strong>{{ item }}</strong>",
				'<td onclick="alert(1)">{% if show ' + operator + " 2 %}{{ item }}{% endif %}",
			)
			expected = LOOP.replace(
				"<strong>{{ item }}</strong>", "{% if show &lt; 2 %}{{ item }}{% endif %}"
			)
			for doc, field, version, filters in self.documents(source):
				with self.subTest(kind=doc.doctype, operator=operator):
					doc.reload()
					self.assertEqual(doc.get(field), expected)
					doc.save()
					doc.reload()
					self.assertEqual(doc.get(field), expected)
					self.assertEqual(self.snapshots(version, filters, field), [expected])

	def test_legacy_markup_can_be_repaired(self):
		broken = LOOP.replace("<tbody>", "<tbody><tr><td>Header</th></tr>")
		for doc, field, *_ in self.documents("<p>Initial</p>"):
			frappe.db.set_value(doc.doctype, doc.name, field, broken)
			doc.reload()
			doc.set(field, LOOP)
			doc.save()
			doc.reload()
			self.assertEqual(doc.get(field), LOOP)

	def test_implicit_row_and_section_ends_before_controls(self):
		for prefix, section, fixed_rows in (
			("<tbody><tr><td>Header<tr><td>X</td></tr>", "tbody", 2),
			("<tbody><tr><th>A<tr><th>B<tr><td>C</tr>", "tbody", 3),
			("<thead><tr><th>A<tbody>", "tbody", 1),
			("<tbody><tr><td>A<tbody><tr><td>B<tbody>", "tbody", 2),
			("<tbody><tr><td>A<tfoot>", "tfoot", 1),
			("<tbody><tr><td>A<thead>", "thead", 1),
		):
			source = LOOP.replace("<tbody>", prefix).replace("</tbody>", f"</{section}>")
			for doc, field, version, filters in self.documents(source):
				with self.subTest(kind=doc.doctype, prefix=prefix):
					doc.reload()
					clean = doc.get(field)
					self.assertIn("{% for item in rows %}<tr>", clean)
					self.assertIn("</tr>{% endfor %}</" + section + ">", clean)
					for rows in ([], ["A", "B"]):
						html = frappe.render_template(clean, {"rows": rows})
						self.assertEqual(html.count("<tr>"), fixed_rows + len(rows))
					doc.set(field, "<p>Change</p>" + source)
					doc.save()
					doc.reload()
					self.assertEqual(doc.get(field), "<p>Change</p>" + clean)
					doc.set(field, source.replace("for item in rows", "if show").replace("endfor", "endif"))
					with self.assertRaisesRegex(frappe.ValidationError, r"HTML \+ Jinja"):
						doc.save()
					doc.reload()
					self.assertEqual(doc.get(field), "<p>Change</p>" + clean)
					self.assertEqual(self.snapshots(version, filters, field), [clean, doc.get(field)])

	def test_legacy_controls_after_optional_end_tags(self):
		for doc, field, version, filters in self.documents("<p>Initial</p>"):
			for first, second in (("td", "th"), ("th", "td"), ("td", "td"), ("th", "th")):
				with self.subTest(kind=doc.doctype, first=first, second=second):
					prefix = f"<table><tbody><tr><{first}>A<{second}>B</{second}>"
					left = f"<{first}>C</{first}>"
					right = f"<{second}>D</{second}>"
					end = "</tr></tbody></table>"
					legacy = prefix + "{% if show %}" + left + "{% else %}" + right + "{% endif %}" + end
					fixed = prefix.replace(">A<", f">A</{first}><")
					moved = "{% if show %}{% else %}{% endif %}" + fixed + left + right + end
					self.assert_displacement_blocked(doc, field, version, filters, legacy, moved)

			for prefix in ("<tbody><tr><td>A<tr><td>B</td></tr>", "<thead><tr><th>A<tbody>"):
				with self.subTest(kind=doc.doctype, prefix=prefix):
					legacy = CONDITION.replace("<tbody>", prefix)
					moved = "{% if show %}{% endif %}" + legacy.replace("{% if show %}", "").replace("{% endif %}", "")
					self.assert_displacement_blocked(doc, field, version, filters, legacy, moved)

	def test_nested_table_keeps_outer_cell_and_row_context(self):
		inner = "<table><tbody><tr><td>Inner</td></tr></tbody></table>"
		outer = "<table><tbody><tr><td>{% if show %}" + inner + "{% endif %}</td></tr></tbody></table>"
		for source in (outer, LOOP.replace("{{ item }}", "{{ item }}" + inner), outer.replace(inner, LOOP)):
			for doc, field, version, filters in self.documents(source):
				with self.subTest(kind=doc.doctype, source=source):
					doc.reload()
					self.assertEqual(doc.get(field), source)
					doc.save()
					doc.reload()
					self.assertEqual(doc.get(field), source)
					self.assertEqual(self.snapshots(version, filters, field), [source])

	def test_implicit_ends_are_scoped_to_the_inner_table(self):
		inner = "<table><thead><tr><th>A<tbody><tr><td>B<th>C<tr><td>D</table>"
		fixed = (
			"<table><thead><tr><th>A</th></tr></thead>"
			"<tbody><tr><td>B</td><th>C</th></tr><tr><td>D</td></tr></tbody></table>"
		)
		outer = "<table><tbody><tr><td>" + inner + "{% if show %}Cell{% endif %}</td></tr></tbody></table>"
		for doc, field, version, filters in self.documents(outer + LOOP):
			doc.reload()
			clean = outer.replace(inner, fixed) + LOOP
			self.assertEqual(doc.get(field), clean)
			doc.save()
			doc.reload()
			self.assertEqual(doc.get(field), clean)
			self.assertEqual(self.snapshots(version, filters, field), [clean])
			for show in (False, True):
				html = frappe.render_template(clean, {"show": show, "rows": ["X", "Y"]})
				self.assertEqual("Cell" in html, show)
				self.assertEqual(html.count("<tr>"), 6)

	def test_legacy_inner_controls_displaced_into_parent_cell(self):
		inner = CONDITION.replace("<tbody>", "<tbody><tr><td>A<tr><td>B</td></tr>")
		outer = "<table><tbody><tr><td>{}</td></tr></tbody></table>"
		bare = inner.replace("{% if show %}", "").replace("{% endif %}", "")
		moved = outer.format("{% if show %}{% endif %}" + bare)
		for doc, field, version, filters in self.documents("<p>Initial</p>"):
			with self.subTest(kind=doc.doctype):
				self.assert_displacement_blocked(doc, field, version, filters, outer.format(inner), moved)

	def test_cell_conditions_next_to_nested_tables_are_independent(self):
		inner = "<table><tbody><tr><td>Inner</td></tr></tbody></table>"
		prefix = "<table><tbody><tr><td>{% if show %}"
		for body in ("Visible{% endif %}", "<br>{% endif %}", "<br>{% endif %}</td><td>"):
			source = prefix + body + inner + "</td></tr></tbody></table>"
			for doc, field, version, filters in self.documents("<p>Initial</p>"):
				legacy = "<table><tbody><tr><td>" + CONDITION + "</td></tr></tbody></table>"
				frappe.db.set_value(doc.doctype, doc.name, field, legacy)
				doc.reload()
				doc.set(field, source)
				doc.save()
				doc.reload()
				self.assertEqual(doc.get(field), source)
				self.assertEqual(self.snapshots(version, filters, field)[-1], source)
