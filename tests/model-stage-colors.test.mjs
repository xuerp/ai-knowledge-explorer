import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";

const STAGES = ["stable", "preview", "pending", "deprecated", "retired"];

const stageColors = (styles, prefix) =>
  STAGES.map((stage) => {
    const block = styles.match(
      new RegExp(
        `${prefix}\\.model-family__release-status em\\.is-${stage},\\s*${prefix}\\.model-version__stage\\.is-${stage} \\{([^}]*)\\}`,
      ),
    );
    assert.ok(block, `missing ${prefix || "light"} rule for ${stage}`);
    return block[1].match(/--stage-fg:\s*([^;]+);/)[1].trim();
  });

test("版本状态标签在产品线列表和版本页共用五种不同颜色，深色模式单独配色", async () => {
  const styles = (await readFile(path.resolve(process.cwd(), "src/styles.css"), "utf8")).replace(
    /\r\n/g,
    "\n",
  );
  for (const prefix of ["", "\\.dark "]) {
    const colors = stageColors(styles, prefix);
    assert.equal(new Set(colors).size, STAGES.length, colors.join(", "));
  }
  for (const selector of [".model-family__release-status em {", ".model-version__stage {"]) {
    const rule = styles.slice(
      styles.lastIndexOf(selector),
      styles.indexOf("}", styles.lastIndexOf(selector)),
    );
    assert.match(rule, /color: var\(--stage-fg\)/);
    assert.match(rule, /background: var\(--stage-bg\)/);
  }
});
