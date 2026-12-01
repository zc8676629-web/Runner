/** 独立 headless Chrome 验收公共拖放；不读取或连接用户日常浏览器。 */
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { executeNativeAction } from '../execution-runtime/native-action.mjs';

const modulePath = process.env.RUNNER_PLAYWRIGHT_MODULE;
if (!modulePath) throw Error('RUNNER_PLAYWRIGHT_MODULE_REQUIRED');
const { chromium } = await import(pathToFileURL(path.resolve(modulePath)));
const output = process.argv[2];
if (!output) throw Error('EXPLICIT_OUTPUT_REQUIRED');
const browser = await chromium.launch({
  executablePath:
    process.env.CHROME_EXECUTABLE_PATH ||
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  headless: true,
});
const results = [];
try {
  for (const product of ['neutral', 'example']) {
    for (const offscreen of [false, true]) {
      for (const mode of ['html5', 'pointer']) {
        const page = await browser.newPage({ viewport: { width: 800, height: 600 } });
        await page.setContent(`<!doctype html><style>#scroll{height:450px;overflow:auto}#source,#target{width:160px;height:80px;background:#ccc;margin:20px}#gap{height:${offscreen ? 1000 : 20}px}</style><div id=scroll><div id=source draggable=${mode === 'html5'}>source</div><div id=gap></div><div id=target>target</div></div><output id=result>unchanged</output><script>
      window.trace=[];
      if (${mode === 'pointer'}) {
        source.addEventListener('mousedown',e=>{window.pointerDragging=true;trace.push(['start',e.isTrusted]);e.preventDefault();});
        document.addEventListener('mouseup',e=>{if(window.pointerDragging && target.contains(e.target)){trace.push(['drop',e.isTrusted]);target.append(source);document.querySelector('#result').textContent='moved';}window.pointerDragging=false;});
      }
      source.addEventListener('dragstart',e=>{trace.push(['start',e.isTrusted]);e.dataTransfer.setData('application/x-runner-fixture','native-payload');});
      target.addEventListener('dragover',e=>e.preventDefault());
      target.addEventListener('drop',e=>{e.preventDefault();trace.push(['drop',e.isTrusted]);if(e.dataTransfer.getData('application/x-runner-fixture')==='native-payload'){target.append(source);document.querySelector('#result').textContent='moved';}});
      </script>`);
        await page.evaluate((product) => {
          window.__runnerAutoTargets = new Map(
            ['source', 'target'].map((id) => {
              const element = document.getElementById(id);
              return [
                id,
                {
                  element,
                  label: element.innerText,
                  url: location.href,
                  token: 'fresh',
                  product_id: product,
                  identity: product + ':fixture',
                },
              ];
            }),
          );
        }, product);
        const receipt = await executeNativeAction(page, {
          operation: 'drag',
          target: 'source',
          dragTarget: 'target',
          observationToken: 'fresh',
          timeoutMs: 3800,
        });
        const state = await page.evaluate(() => ({
          result: document.querySelector('#result').textContent,
          parent: source.parentElement.id,
          trace,
        }));
        results.push({ product, offscreen, mode, receipt, state });
        assert.equal(receipt.dispatched, true, JSON.stringify(results.at(-1)));
        assert.equal(state.result, 'moved', JSON.stringify(results.at(-1)));
        assert.equal(state.parent, 'target');
        assert.deepEqual(state.trace, [
          ['start', true],
          ['drop', true],
        ]);
        await page.close();
      }
    }
  }
} finally {
  await browser.close();
  await fs.mkdir(path.dirname(output), { recursive: true });
  await fs.writeFile(output, JSON.stringify({ results }, null, 2) + '\n');
}
console.log(JSON.stringify({ status: 'PASS', scenarios: results.length, output }));
