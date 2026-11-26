import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

const source = fs.readFileSync(new URL("../src/components/ui/button.tsx", import.meta.url), "utf8");

test("Button exposes the D-09 size scale", () => {
  for (const size of ["xs", "sm", "md", "icon-sm", "icon"]) {
    assert.match(source, new RegExp(`(?:^|[\\s\\\"])(?:${size.replace("-", "\\-")})(?:[\\s\\\"]|:)`));
  }
  assert.match(source, /xs:\s*"h-7 gap-1 px-2 text-xs"/);
  assert.match(source, /sm:\s*"h-8 gap-1\.5 px-3 text-xs"/);
  assert.match(source, /md:\s*"h-10 gap-2 px-4 text-sm"/);
  assert.match(source, /"icon-sm":\s*"h-8 w-8 px-0"/);
  assert.match(source, /icon:\s*"h-9 w-9 px-0"/);
  assert.match(source, /size = "md"/);
});
