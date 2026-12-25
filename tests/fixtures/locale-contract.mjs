import assert from "node:assert/strict";

export function flattenLocale(value, prefix = "", entries = new Map()) {
  for (const [key, item] of Object.entries(value)) {
    const fullKey = prefix ? `${prefix}.${key}` : key;
    if (item && typeof item === "object" && !Array.isArray(item)) flattenLocale(item, fullKey, entries);
    else entries.set(fullKey, String(item));
  }
  return entries;
}

function placeholders(value) {
  return [...value.matchAll(/{{\s*([^}\s]+)\s*}}/g)].map((match) => match[1]).sort();
}

export function assertLocaleKeysAndPlaceholders(name, entries, english) {
  const categories = new Intl.PluralRules(name).resolvedOptions().pluralCategories;
  const expected = new Map(english);
  for (const key of english.keys()) {
    if (!key.endsWith("_one")) continue;
    const base = key.slice(0, -"_one".length);
    const other = `${base}_other`;
    if (!english.has(other)) {
      // English can add a singular next to its base text. Other languages may use the base text alone.
      if (english.has(base) && !entries.has(key)) expected.delete(key);
      continue;
    }
    expected.delete(key);
    expected.delete(other);
    // i18next also accepts the base key for languages with a single form.
    if (categories.length === 1 && entries.has(base)) {
      expected.set(base, english.get(other));
    } else {
      for (const category of categories) {
        const localizedKey = `${base}_${category}`;
        expected.set(localizedKey, english.get(localizedKey) ?? english.get(other));
      }
    }
  }
  assert.deepEqual([...entries.keys()].sort(), [...expected.keys()].sort(), `${name} locale keys differ`);
  for (const [key, value] of expected) {
    assert.deepEqual(placeholders(entries.get(key)), placeholders(value), `${name}:${key} placeholders differ`);
  }
}
