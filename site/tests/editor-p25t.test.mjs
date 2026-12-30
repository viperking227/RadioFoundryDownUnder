// SPDX-License-Identifier: MIT
// Copyright (c) 2026 The RadioFoundry Authors
// The Codeplug Editor's P25T tab: independent preset checkboxes, codeplug persistence and reload.

import assert from "node:assert/strict";
import { openEditor, pageTest } from "./editorpage.mjs";
import { decode } from "../static/js/codeplug/model.js";
import { CodeplugImage } from "../static/js/codeplug/image.js";
import { decodeArea, KEY } from "../static/js/codeplug/kv.js";

const box = (p, id) => p.root.querySelector(`#p25t-${id}`);
const toggle = (p, id, checked) => {
	const input = box(p, id);
	assert.ok(input, id);
	input.checked = checked;
	input.fire("change");
};

pageTest("P25T presets are independent, save their masks and survive an editor reload", async () => {
	const p = await openEditor();
	p.tab("P25T");
	assert.equal(box(p, "site-nsw").checked, true);
	assert.equal(box(p, "site-vic").checked, false);
	assert.equal(box(p, "roam-nsw").checked, true);
	assert.equal(box(p, "roam-vic").checked, false);

	toggle(p, "site-vic", true);
	assert.equal(p.model.general.p25SitePresets, 3);
	assert.equal(box(p, "site-nsw").checked, true);
	assert.equal(box(p, "site-vic").checked, true);
	toggle(p, "roam-nsw", false);
	toggle(p, "site-nsw", false);
	toggle(p, "roam-vic", false);
	assert.equal(p.model.general.p25SitePresets, 2);
	assert.equal(p.model.general.p25RoamPresets, 0);

	p.press("Codeplug File (.bin)");
	assert.equal(p.saved.length, 1);
	const saved = new Uint8Array(await p.saved[0].arrayBuffer());
	const general = decode(CodeplugImage.from(saved)).general;
	assert.equal(general.p25SitePresets, 2);
	assert.equal(general.p25RoamPresets, 0);

	await p.open("presets.bin", saved);
	p.tab("P25T");
	assert.equal(box(p, "site-nsw").checked, false);
	assert.equal(box(p, "site-vic").checked, true);
	assert.equal(box(p, "roam-nsw").checked, false);
	assert.equal(box(p, "roam-vic").checked, false);
});

pageTest("P25T presets disable unverified jurisdictions and enable SA independently", async () => {
	const p = await openEditor();
	p.tab("P25T");
	for (const prefix of ["site", "roam"]) {
		for (const id of ["nsw", "vic", "qld", "sa", "wa", "tas", "nt", "act"]) {
			const input = box(p, `${prefix}-${id}`);
			assert.ok(input, `${prefix}-${id}`);
			assert.equal(input.disabled, !["nsw", "vic", "sa"].includes(id), `${prefix}-${id}`);
			if (input.disabled) assert.equal(input.checked, false);
		}
	}
	toggle(p, "site-sa", true);
	assert.equal(p.model.general.p25SitePresets, 9);
	assert.equal(box(p, "site-nsw").checked, true);
	toggle(p, "roam-sa", true);
	assert.equal(p.model.general.p25RoamPresets, 9);
	toggle(p, "site-nsw", false);
	toggle(p, "roam-nsw", false);
	assert.equal(p.model.general.p25SitePresets, 8);
	assert.equal(p.model.general.p25RoamPresets, 8);

	p.press("Codeplug File (.bin)");
	const saved = new Uint8Array(await p.saved[0].arrayBuffer());
	const entries = decodeArea(saved).entries;
	assert.deepEqual(entries.find((entry) => entry.key === KEY.p25SitePresets).value, Uint8Array.of(8));
	assert.deepEqual(entries.find((entry) => entry.key === KEY.p25RoamPresets).value, Uint8Array.of(8));
});
