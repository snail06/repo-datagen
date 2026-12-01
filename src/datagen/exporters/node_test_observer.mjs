import { resolve, relative, sep } from 'node:path';
import { run } from 'node:test';
import { registerHooks } from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = process.cwd();
const importMap = JSON.parse(readFileSync(0, 'utf8'));
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith('file:') && /^\.\.?\//.test(specifier)) {
      const parent = relative(root, fileURLToPath(context.parentURL)).split(sep).join('/');
      const key = `${parent}::${specifier}`;
      if (Object.hasOwn(importMap, key)) {
        return nextResolve(pathToFileURL(resolve(root, importMap[key])).href, context);
      }
    }
    return nextResolve(specifier, context);
  },
});
const files = process.argv.slice(2).map(file => resolve(root, file));
const outcomes = Object.create(null);
let errors = false;
// Harbor already supplies a fresh sandbox per trial. One selected file needs no child runner.
const events = run({ files, isolation: 'none', concurrency: 1 });
for await (const { type, data } of events) {
  if (type !== 'test:pass' && type !== 'test:fail') continue;
  if (data.details?.type === 'suite' || data.details?.error?.failureType === 'subtestsFailed') continue;
  if (!data.file || !files.includes(resolve(root, data.file)) || !data.line) {
    if (type === 'test:fail') errors = true;
    continue;
  }
  const file = relative(root, data.file).split(sep).join('/');
  const id = `${file}::${data.line}:${data.column}:${data.name}`;
  const failure = data.details?.error;
  const status = data.skip || data.todo ? 'skip'
    : type === 'test:pass' ? 'pass'
    : failure?.cause?.code === 'ERR_ASSERTION' ? 'fail' : 'error';
  outcomes[id] = id in outcomes ? 'error' : status;
}
process.stdout.write(JSON.stringify({ outcomes, errors }));
