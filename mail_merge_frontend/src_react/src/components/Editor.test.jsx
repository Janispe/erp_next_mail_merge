import React, { act, useEffect, useRef } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Editor } from "./Editor.jsx";

vi.mock("@tiptap/react", async (original) => ({ ...await original(), BubbleMenu: () => null }));

beforeEach(() => {
	vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
	vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} unobserve() {} });
});
afterEach(() => vi.unstubAllGlobals());

// Like the preview in App, read on the first parent effect, before a second
// render can publish the editor's updated safety state.
function Preview({ template, renderPreview }) {
	const contentRef = useRef(null);
	useEffect(() => {
		renderPreview(contentRef.current?.getHtml() ?? template.htmlContent);
	}, [template.id]);
	return <Editor template={template} canWrite contentRef={contentRef} />;
}

it.each(["HTML + Jinja", "Textbaustein (Rich Text)"])(
	"uses the untouched source for the first automatic preview in %s",
	async (content_type) => {
		const element = document.createElement("div");
		document.body.append(element);
		const root = createRoot(element);
		const renderPreview = vi.fn();
		const open = (id, htmlContent) => act(async () => {
			root.render(<Preview template={{ id, content_type, htmlContent }} renderPreview={renderPreview} />);
		});
		const source = '<p class="text-right">Initial</p><table><tbody>{% if show %}<tr><td>Flag</td></tr>{% endif %}</tbody></table>';
		try {
			await open(1, "<p>Previous</p>");
			await open(2, source);
			expect(renderPreview.mock.calls[1]).toEqual([source]);
			expect(element.querySelector(".editor-unsafe-banner").textContent).toContain("HTML + Jinja");
			await open(3, "<p>Next</p>");
			expect(element.querySelector(".editor-unsafe-banner")).toBeNull();
			expect(renderPreview.mock.calls[2]).toEqual(["<p>Next</p>"]);
		} finally {
			await act(async () => root.unmount());
			element.remove();
		}
	}
);
