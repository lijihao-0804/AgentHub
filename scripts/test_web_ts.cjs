// Offline TS fixtures are compiled as CommonJS even on Node 20 (no native TS).
const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const web = path.resolve(__dirname, '../apps/web');
const ts = createRequire(path.join(web, 'package.json'))('typescript');

function relativeSource(importer, name) {
  const base = path.resolve(path.dirname(importer), name);
  for (const filename of [base, base + '.ts', base + '.tsx', path.join(base, 'index.ts'), path.join(base, 'index.tsx')]) {
    if (fs.statSync(filename, { throwIfNoEntry: false })?.isFile()) return path.relative(web, filename);
  }
  throw new Error(`Cannot resolve ${name} from ${importer}`);
}

function runMts(filename) {
  const modules = new Map();
  function load(file) {
    if (modules.has(file)) return modules.get(file);
    const { outputText } = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
      fileName: file.replace(/\.mts$/, '.ts'),
      compilerOptions: {
        module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true,
      },
    });
    const exports = {};
    modules.set(file, exports);
    const localRequire = createRequire(file);
    new Function('exports', 'require', outputText)(exports, name => name.startsWith('.')
      ? load(path.join(web, relativeSource(file, name))) : localRequire(name));
    return exports;
  }
  load(filename);
}

module.exports = { relativeSource };
if (require.main === module) runMts(process.argv[2]);
