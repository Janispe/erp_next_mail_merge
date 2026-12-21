import { describe, it, expect } from "vitest";
import { Editor } from "@tiptap/core";
import { buildExtensions } from "./extensions.js";
import { decorateForTiptap, serializeToTokens, tokenMultiset } from "./tokens.js";
import { validateJinjaBalance, diffTokens, safeRowControls } from "./validateJinja.js";

// Voller Round-Trip: DB-HTML -> decorate -> echter TipTap-Parse -> getHTML -> serialize.
function roundTrip(dbHtml) {
	const editor = new Editor({
		element: document.createElement("div"),
		extensions: buildExtensions(),
		content: decorateForTiptap(dbHtml),
	});
	const out = serializeToTokens(editor.getHTML());
	editor.destroy();
	return out;
}

function expectTokensPreserved(dbHtml) {
	const out = roundTrip(dbHtml);
	const d = diffTokens(dbHtml, out);
	expect(d.lost).toEqual({});
	expect(d.added).toEqual({});
	// keine Escapes/Sentinel-Reste
	expect(out).not.toMatch(/&quot;|&amp;quot;/);
	expect(out).not.toMatch(/[\uE000\uE001]/);
	return out;
}

describe("Token-Round-Trip", () => {
	it("behält die Klassen von Absätzen und Überschriften beim erneuten Speichern", () => {
		const db =
			'<p class="text-right">{{ betrag }}</p>' +
			'<h2 class="brief-titel" style="text-align: center">{{ titel }}</h2>';
		const once = expectTokensPreserved(db);
		const twice = expectTokensPreserved(once);
		expect(twice).toBe(once);
		const doc = new DOMParser().parseFromString(twice, "text/html");
		expect(doc.querySelector("p").className).toBe("text-right");
		expect(doc.querySelector("h2").className).toBe("brief-titel");
		expect(doc.querySelector("h2").style.textAlign).toBe("center");
	});

	it("trennt Vorlagenklassen von Quill-Ausrichtung und temporärem Editor-Markup", () => {
		const out = expectTokensPreserved(
			'<p class="summe ql-align-right betrag hv-page-sim-next hv-footer-source-row ProseMirror-selectednode" ' +
			'onclick="void 0" data-test="v"><span style="font-size: 13pt">{{ betrag }}</span></p>' +
			'<h1 class="hv-footer-source">Titel</h1><h3>Hinweis</h3>' +
			'<p class="&#123;&#123;ausdruck&#125;&#125;">Text</p>'
		);
		const doc = new DOMParser().parseFromString(out, "text/html");
		expect(doc.querySelector("p").className).toBe("summe betrag");
		expect(doc.querySelector("p").style.textAlign).toBe("right");
		expect(doc.querySelector("p span").style.fontSize).toBe("13pt");
		expect(doc.querySelector("[onclick], [data-test], h1[class], h3[class], p:last-child[class]")).toBeNull();
	});

	it("einfacher Platzhalter im Absatz", () => {
		expectTokensPreserved("<p>Sehr geehrte/r {{ person.nachname }},</p>");
	});

	it("custom {{$ $}}-Token", () => {
		expectTokensPreserved("<p>Wert: {{$ custom.spezialwert $}} Ende</p>");
	});

	it("Platzhalter in Mark (fett)", () => {
		expectTokensPreserved("<p>Offen: <strong>{{ offener_betrag }}</strong></p>");
	});

	it("Marks um Chips bleiben nach Round-Trip erhalten", () => {
		// <strong>/<em>/<u> und Inline-Stil-Marks (textStyle: font-size) wrappen die atomare
		// Chip-NodeView; ohne `marks: "_"` auf dem Chip-Node würden sie beim Parse verschluckt.
		const bold = roundTrip("<p>Offener Betrag: <strong>{{ offener_betrag }}</strong> EUR</p>");
		expect(bold).toMatch(/<strong>\{\{\s*offener_betrag\s*\}\}<\/strong>/);

		const italic = roundTrip("<p><em>{{ person.nachname }}</em></p>");
		expect(italic).toMatch(/<em>\{\{\s*person\.nachname\s*\}\}<\/em>/);

		const sized = roundTrip(
			'<p>Wert: <span style="font-size: 14pt">{{ offener_betrag }}</span></p>'
		);
		expect(sized).toMatch(/font-size:\s*14pt[^>]*>\{\{\s*offener_betrag\s*\}\}</);

		const bausteinFett = roundTrip(
			'<p><strong>{{ baustein("Anrede") }}</strong></p>'
		);
		expect(bausteinFett).toMatch(/<strong>\{\{\s*baustein\("Anrede"\)\s*\}\}<\/strong>/);
	});

	it("Umlaute und mehrere Platzhalter", () => {
		expectTokensPreserved(
			"<p>Objekt {{ objekt.bezeichnung }} in {{ standort.bezeichnung }} – Größe {{ objekt.qm }} m²</p>"
		);
	});

	it("Baustein mit Quotes und Umlaut bleibt roh", () => {
		const out = expectTokensPreserved('<div>{{ baustein("Fußzeile Zahlungsdaten") }}</div>');
		expect(out).toContain('{{ baustein("Fußzeile Zahlungsdaten") }}');
	});

	it("Block-Level {% if %} zwischen Absätzen", () => {
		const out = expectTokensPreserved(
			"<p>Text vorher.</p>\n{% if first %}\n<p>Bedingter Absatz {{ offener_betrag }}.</p>\n{% endif %}\n<p>Danach.</p>"
		);
		expect(out).toContain("{% if first %}");
		expect(out).toContain("{% endif %}");
	});

	it("Inline {% %} innerhalb eines Absatzes", () => {
		expectTokensPreserved("<p>A {% if x %}nur wenn x{% endif %} B</p>");
	});

	it("Tabellen-Zeilen-Loop bleibt erhalten", () => {
		const db =
			"<table><thead><tr><th>Rechnung</th><th style=\"text-align: right\">Offen</th></tr></thead>" +
			"<tbody>\n{% for row in payments %}\n" +
			'<tr><td>{{ row.sales_invoice }}</td><td style="text-align: right">{{ row.outstanding }}</td></tr>\n' +
			"{% endfor %}\n</tbody></table>";
		const out = expectTokensPreserved(db);
		expect(out).toContain("{% for row in payments %}");
		expect(out).toContain("{% endfor %}");
		// Reihenfolge: for vor <tr>, endfor danach
		expect(out).toMatch(/\{%\s*for row in payments\s*%\}[\s\S]*<tr[\s\S]*<\/tr>[\s\S]*\{%\s*endfor\s*%\}/);
	});

	it("Tabellen-Rahmen-Flag (data-hv-borders) round-trippt", () => {
		const withBorders = roundTrip(
			'<table data-hv-borders="1"><tbody><tr><td><p>A</p></td><td><p>B</p></td></tr></tbody></table>'
		);
		expect(withBorders).toContain("data-hv-borders");
		const without = roundTrip(
			"<table><tbody><tr><td><p>A</p></td><td><p>B</p></td></tr></tbody></table>"
		);
		expect(without).not.toContain("data-hv-borders");
	});

	it("legacy data-token Chip round-trippt (Abwärtskompatibilität)", () => {
		const legacy =
			'<p>Hallo <span class="chip" data-group="person" data-token="{{ person.vorname }}" contenteditable="false">person.vorname</span>!</p>';
		const out = serializeToTokens(
			new Editor({
				element: document.createElement("div"),
				extensions: buildExtensions(),
				content: legacy,
			}).getHTML()
		);
		expect(tokenMultiset(out)).toEqual({ "{{ person.vorname }}": 1 });
	});
});

describe("Klick-Vorschau", () => {
	it("Platzhalter-Node dispatcht Token, Gruppe und Position", () => {
		window.__hvBausteinLayoutMode = true;
		window.__hvPlaceholderLayoutPreviews = {
			"{{ person.nachname }}": '<span class="hv-preview-field">Schmitz</span>',
		};
		const editor = new Editor({
			element: document.createElement("div"),
			extensions: buildExtensions(),
			content: decorateForTiptap("<p>{{ person.nachname }}</p>"),
		});
		let detail = null;
		const onPreview = (event) => { detail = event.detail; };
		window.addEventListener("hv-dynamic-preview-popover", onPreview);
		const node = editor.view.dom.querySelector('[data-hv-kind="placeholder"]');
		node.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));

		expect(detail?.token).toBe("{{ person.nachname }}");
		expect(detail?.group).toBe("person");
		expect(detail?.rect).toEqual(expect.objectContaining({ left: expect.any(Number), bottom: expect.any(Number) }));

		window.removeEventListener("hv-dynamic-preview-popover", onPreview);
		editor.destroy();
		delete window.__hvBausteinLayoutMode;
		delete window.__hvPlaceholderLayoutPreviews;
	});
});

describe("if-Bedingungen (inline hvIf)", () => {
	it("einfache truthy-Bedingung", () => {
		const out = expectTokensPreserved("<p>a</p>\n{% if first %}\n<p>x</p>\n{% endif %}\n<p>b</p>");
		expect(out).toContain("{% if first %}");
		expect(out).toContain("{% endif %}");
	});
	it("dotted field truthy", () => {
		const out = expectTokensPreserved("<p>a</p>\n{% if objekt.von %}\n<p>x</p>\n{% endif %}");
		expect(out).toContain("{% if objekt.von %}");
	});
	it("Vergleich == bleibt erhalten (Feld-Chip + Text)", () => {
		const out = expectTokensPreserved('<p>a</p>\n{% if statuscode == "2" %}\n<p>x</p>\n{% endif %}');
		expect(out).toContain('{% if statuscode == "2" %}');
	});
	it("komplexer Ausdruck/set bleibt atomar und erhalten", () => {
		expectTokensPreserved(
			'<p>a</p>\n{% set x = frappe.db.get_value("Y", n) %}\n{% if x %}\n<p>x</p>\n{% endif %}'
		);
	});
});

describe("if-Container (hvIfBlock)", () => {
	it("if + endif werden bei decorateForTiptap zu einem if-block-Container", () => {
		const decorated = decorateForTiptap(
			"<p>a</p>\n{% if first %}\n<p>x</p>\n{% endif %}\n<p>b</p>"
		);
		// Container existiert
		expect(decorated).toMatch(/data-hv-kind="if-block"/);
		// hvIf-Header ist im Container
		expect(decorated).toMatch(/data-hv-kind="if-block"[\s\S]*data-hv-kind="if"/);
		// endif-jinja-block ist NICHT mehr separat im Output
		expect(decorated).not.toMatch(/data-hv-token="\{%\s*endif\s*%\}"/);
	});
	it("verschachtelte ifs erzeugen verschachtelte Container", () => {
		const decorated = decorateForTiptap(
			"{% if a %}\n<p>x</p>\n{% if b %}\n<p>y</p>\n{% endif %}\n<p>z</p>\n{% endif %}"
		);
		// Zwei Container im Output
		const matches = decorated.match(/data-hv-kind="if-block"/g) || [];
		expect(matches.length).toBe(2);
	});
	it("if mit else: Container entsteht, else bekommt data-hv-branch", () => {
		const decorated = decorateForTiptap(
			"{% if a %}\n<p>x</p>\n{% else %}\n<p>y</p>\n{% endif %}"
		);
		expect(decorated).toMatch(/data-hv-kind="if-block"/);
		expect(decorated).toMatch(/data-hv-branch="else"/);
	});
	it("if/elif/else: Container mit beiden Branch-Markern", () => {
		const decorated = decorateForTiptap(
			"{% if a %}\n<p>x</p>\n{% elif b %}\n<p>y</p>\n{% else %}\n<p>z</p>\n{% endif %}"
		);
		expect(decorated).toMatch(/data-hv-kind="if-block"/);
		expect(decorated).toMatch(/data-hv-branch="elif"/);
		expect(decorated).toMatch(/data-hv-branch="else"/);
	});
	it("if/else Round-Trip preserved", () => {
		const out = expectTokensPreserved(
			"{% if a %}\n<p>x</p>\n{% else %}\n<p>y</p>\n{% endif %}"
		);
		expect(out).toContain("{% if a %}");
		expect(out).toContain("{% else %}");
		expect(out).toContain("{% endif %}");
	});
	it("verschachtelter if + endif Round-Trip", () => {
		expectTokensPreserved(
			"{% if a %}\n<p>x</p>\n{% if b %}\n<p>y</p>\n{% endif %}\n<p>z</p>\n{% endif %}"
		);
	});
});

describe("Mehrfach-Leerzeichen -> geschützte Leerzeichen", () => {
	const NBSP = String.fromCharCode(160);
	it("Lauf aus >=2 Leerzeichen wird zu nbsp (Kästchen bleibt erhalten)", () => {
		const out = serializeToTokens("<p>[      ] Auszug</p>");
		// 6 reguläre Leerzeichen -> 6 nbsp (als &nbsp; oder U+00A0 serialisiert)
		const normalized = out.replace(/&nbsp;/g, NBSP);
		expect(normalized).toContain(`[${NBSP.repeat(6)}]`);
		expect(normalized).toContain("Auszug");
	});
	it("einzelne Leerzeichen bleiben normal (Umbruch erhalten)", () => {
		const out = serializeToTokens("<p>Hallo Welt</p>");
		expect(out).toContain("Hallo Welt");
		expect(out).not.toContain(NBSP);
		expect(out).not.toContain("&nbsp;");
	});
});

describe("validateJinjaBalance", () => {
	it("balanciert", () => {
		expect(validateJinjaBalance("{% if a %}x{% endif %}").ok).toBe(true);
		expect(validateJinjaBalance("{% for r in xs %}y{% endfor %}").ok).toBe(true);
		expect(validateJinjaBalance("{% if a %}{% else %}{% endif %}").ok).toBe(true);
	});
	it("offener Block", () => {
		const r = validateJinjaBalance("{% if a %}x");
		expect(r.ok).toBe(false);
		expect(r.errors.length).toBe(1);
	});
	it("überzähliges endif", () => {
		expect(validateJinjaBalance("x{% endif %}").ok).toBe(false);
	});
	it("falsche Verschachtelung", () => {
		expect(validateJinjaBalance("{% if a %}{% endfor %}").ok).toBe(false);
	});
});

it("blocks a displaced row condition even with identical tokens", () => {
	const source = "<table><tbody>{% if show %}<tr><td>Row</td></tr>{% endif %}</tbody></table>";
	const back = roundTrip(source);
	expect(tokenMultiset(back)).toEqual(tokenMultiset(source));
	expect(diffTokens(source, back).ok).toBe(false);
});

it("tracks the repeated row across imports without restricting cell or table conditions", () => {
	const fixed = "<tr><td>Fixed</td></tr>";
	const loop = "{% for x in doc.rows %}<tr><td>{{ x }}</td></tr>{% endfor %}";
	const table = (body) => `<table><tbody>${body}</tbody></table>`;
	const source = table(fixed + loop);
	const once = roundTrip(source);
	expect(diffTokens(source, once).ok).toBe(true);
	expect(diffTokens(once, roundTrip(once)).ok).toBe(true);
	expect(diffTokens(source, table(loop + fixed)).ok).toBe(false);
	expect(safeRowControls(table(loop.replace("</tr>", "</tr>" + fixed)))).toBe(false);
	expect(safeRowControls("{% if show %}" + table(fixed) + "{% endif %}")).toBe(true);
	expect(safeRowControls(table("<tr><td>{% if ok %}{{ x }}{% endif %}</td></tr>"))).toBe(true);
});
