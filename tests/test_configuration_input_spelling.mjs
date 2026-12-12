import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import ts from "typescript";

const root = resolve(import.meta.dirname, "..");
const configurationFiles = [
  "components/project/outfit-import-panel.tsx",
  "components/project/project-picker-modal.tsx",
  "components/project/unity-project-creation-modal.tsx",
  "components/settings/checkpoint-storage-panel.tsx",
  "components/settings/data-root-settings-panel.tsx",
  "components/settings/external-agent-connectors-panel.tsx",
  "components/settings/provider-settings.tsx",
  "components/settings/settings-search-navigation.tsx",
  "components/settings/settings-workspace.tsx",
  "components/settings/instructions-settings-section.tsx",
  "components/settings/telegram-settings-panel.tsx",
  "components/settings/theme-color-editor.tsx",
  "components/sidebar/delete-project-dialog.tsx",
  "components/sidebar/sidebar.tsx",
  "components/skills/path-to-skill-capture-panel.tsx",
  "components/skills/skill-package-audit-list.tsx",
  "components/skills/skill-package-manager-panel.tsx",
  "components/skills/skills-workspace.tsx",
  "components/ui/action-dialog.tsx",
];
const controlFiles = [
  ["components/ui/input.tsx", "Input"],
  ["components/ui/textarea.tsx", "Textarea"],
  ["components/ui/switch.tsx", "Switch"],
  ["components/ui/slider.tsx", "Slider"],
];
const prose = new Set(["agentNotes", "governanceReason", "draft.whenToUse || \"\"", "draft.description || \"\"",
  "draft.sideEffects || \"\"", "draft.backupRestore || \"\"", "draft.instructions || \"\""]);
const nonText = new Set(["checkbox", "file", "hidden", "radio", "range"]);
const failures = [];
const sharedProseFields = new Map([
  ["components/skills/skills-workspace.tsx", ["draft.whenToUse", "draft.description", "draft.sideEffects", "draft.backupRestore", "draft.instructions"]],
  ["components/settings/instructions-settings-section.tsx", ["agentNotes"]],
  ["components/settings/support-feedback-panel.tsx", ["value"]],
  ["components/settings/memory-settings.tsx", ["draftText"]],
  ["components/settings/memory-review-inbox.tsx", ["editedText"]],
  ["components/chat/session-handoff-card.tsx", ["reply"]],
  ["components/chat/session-handoff-send.tsx", ["goal"]],
  ["components/approvals/approval-revision-editor.tsx", ["reason"]],
]);

for (const file of configurationFiles) {
  const path = resolve(root, "src", file);
  const source = ts.createSourceFile(path, readFileSync(path, "utf8"), ts.ScriptTarget.Latest, true);
  const visit = node => {
    if ((ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node))
        && ["input", "textarea"].includes(node.tagName.getText(source))) {
      const attributes = new Map(node.attributes.properties.filter(ts.isJsxAttribute).map(attr => [attr.name.getText(source), attr.initializer]));
      const type = attributes.get("type")?.text ?? "text";
      const value = attributes.get("value")?.expression?.getText(source);
      if (!nonText.has(type) && !attributes.has("readOnly") && !prose.has(value)) {
        const expected = type === "number"
          ? { spellCheck: "{false}" }
          : { spellCheck: "{false}", autoCorrect: '"off"', autoCapitalize: '"off"' };
        for (const [name, expectedValue] of Object.entries(expected)) {
          const actual = attributes.get(name)?.getText(source);
          if (actual !== expectedValue) {
            const { line } = source.getLineAndCharacterOfPosition(node.getStart(source));
            failures.push(`${file}:${line + 1} needs ${name}=${expectedValue}`);
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(source);
}

assert.deepEqual(failures, []);
for (const [file, fields] of sharedProseFields) {
  const path = resolve(root, "src", file);
  const source = ts.createSourceFile(path, readFileSync(path, "utf8"), ts.ScriptTarget.Latest, true);
  const found = new Set();
  function visit(node) {
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
      const tag = node.tagName.getText(source);
      if (["input", "textarea", "Input", "Textarea"].includes(tag)) {
        const attributes = node.attributes.properties.filter(ts.isJsxAttribute);
        const value = attributes.find(attr => attr.name.getText(source) === "value")?.initializer?.expression?.getText(source);
        const field = fields.find(name => value === name || value?.startsWith(name + " ||"));
        if (field) {
          assert.ok(["Input", "Textarea"].includes(tag), `${file} ${field} uses a shared control`);
          const spellCheck = attributes.find(attr => attr.name.getText(source) === "spellCheck");
          assert.ok(spellCheck && (!spellCheck.initializer || spellCheck.initializer.getText(source) === "{true}"),
            `${file} ${field} explicitly keeps spelling suggestions`);
          found.add(field);
        }
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(source);
  assert.deepEqual([...found].sort(), [...fields].sort(), file);
}
for (const [file, component] of controlFiles) {
  const source = readFileSync(resolve(root, "src", file), "utf8");
  assert.match(source, new RegExp(`export const ${component} = forwardRef`), `${file} keeps its forwarded native ref`);
}
assert.doesNotMatch(readFileSync(resolve(root, "src/components/chat/composer-link-input.tsx"), "utf8"), /spellCheck=\{false\}/,
  "chat prose keeps its normal spelling behavior");
console.log("PASS configuration fields and chat prose spelling settings");
