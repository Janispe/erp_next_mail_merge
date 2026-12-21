// Jinja-Sicherheitsnetze für den Editor:
//  - validateJinjaBalance: warnt vor offenen/überzähligen {% if/for %}-Blöcken (nicht-blockierend).
//  - assertTokenPreservation: HARTER Check, dass beim Serialisieren kein Token verloren geht
//    oder hinzukommt (blockiert Speichern bei Verlust — z. B. exotische, nicht modellierte Loops).

import { tokenMultiset } from "./tokens.js";

const OPENERS = { if: "endif", for: "endfor", block: "endblock", with: "endwith" };
const CLOSERS = new Set(Object.values(OPENERS));
const NEUTRAL = new Set(["else", "elif", "endif", "endfor", "endblock", "endwith"]);

// Liefert { ok, errors: [string] }. errors leer => balanciert.
export function validateJinjaBalance(html) {
	const errors = [];
	const stack = [];
	const re = /\{%-?\s*(\w+)/g;
	let m;
	while ((m = re.exec(html || "")) !== null) {
		const tag = m[1];
		if (tag in OPENERS) {
			stack.push(tag);
		} else if (CLOSERS.has(tag)) {
			const expectedOpener = Object.keys(OPENERS).find((o) => OPENERS[o] === tag);
			const top = stack[stack.length - 1];
			if (!top) {
				errors.push(`{% ${tag} %} ohne zugehöriges {% ${expectedOpener} %}`);
			} else if (top !== expectedOpener) {
				errors.push(`{% ${tag} %} passt nicht zum offenen {% ${top} %}`);
				stack.pop();
			} else {
				stack.pop();
			}
		}
		// else/elif: keine Stack-Wirkung
		void NEUTRAL;
	}
	for (const open of stack) {
		errors.push(`{% ${open} %} ohne {% ${OPENERS[open]} %}`);
	}
	return { ok: errors.length === 0, errors };
}

// Vergleicht das Token-Multiset von Quelle (DB-HTML) und serialisiertem Ergebnis.
// Liefert { ok, lost: {token:count}, added: {token:count} }.
export function diffTokens(before, after) {
	const a = tokenMultiset(before);
	const b = tokenMultiset(after);
	const lost = {};
	const added = {};
	for (const k of Object.keys(a)) {
		const d = (a[k] || 0) - (b[k] || 0);
		if (d > 0) lost[k] = d;
	}
	for (const k of Object.keys(b)) {
		const d = (b[k] || 0) - (a[k] || 0);
		if (d > 0) added[k] = d;
	}
	return { ok: Object.keys(lost).length === 0 && Object.keys(added).length === 0 && safeRowControls(before, after), lost, added };
}

// Comments stay at the row boundary during HTML parsing. Plain Jinja text
// would already have moved before the table by the time we inspect the DOM.
function rowControls(html) {
	if (!html?.includes("{%") || !/<table\b/i.test(html)) return [];
	const tokens = [];
	const fragment = document.createElement("template");
	fragment.innerHTML = html.replace(/{%[\s\S]*?%}/g, (token) =>
		`<!--row-control-${tokens.push(token) - 1}-->`
	);
	const walker = document.createTreeWalker(fragment.content, NodeFilter.SHOW_COMMENT | NodeFilter.SHOW_ELEMENT);
	const positions = [];
	let table = 0, row = 0;
	while (walker.nextNode()) {
		const node = walker.currentNode;
		if (node.tagName === "TABLE") table++;
		if (node.tagName === "TR") row++;
		if (node.nodeType !== Node.COMMENT_NODE || !node.parentElement?.matches("table,thead,tbody,tfoot,tr")) continue;
		const marker = /^row-control-(\d+)$/.exec(node.data);
		if (!marker) continue;
		const token = tokens[Number(marker[1])]?.replace(/\s+/g, " ").trim();
		if (positions.length % 2 === 0) {
			if (!/^{%\s*for [a-zA-Z_]\w* in [a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*\s*%}$/.test(token)) return null;
		} else {
			const start = positions.at(-1);
			if (!/^{%\s*endfor\s*%}$/.test(token) || start.table !== table || start.row + 1 !== row) return null;
		}
		positions.push({ table, row, token });
	}
	return positions.length % 2 ? null : positions;
}

export function safeRowControls(before, after = before) {
	const original = rowControls(before);
	return original !== null && (before === after || JSON.stringify(original) === JSON.stringify(rowControls(after)));
}
