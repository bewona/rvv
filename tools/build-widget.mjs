// Builds api/data/words.json and api/data/signs.json (served only by personal links) from index.html, so the widget data never drifts from the site.
// Usage: node tools/build-widget.mjs  (needs puppeteer-core and Google Chrome)
import puppeteer from 'puppeteer-core';
import fs from 'node:fs';
const root = process.env.RVV_ROOT || new URL('..', import.meta.url).pathname;
let html = fs.readFileSync(root + 'index.html', 'utf8');
const end = html.lastIndexOf('}\n</script>');
if (end < 0) throw new Error('script block end not found');
html = html.slice(0, end) +
  'window.__EXPORT={signs:S.map(s=>({id:s.id,cat:s.cat,catNl:CATS[s.cat][0],catRu:CATS[s.cat][1],nl:s.nl,ru:s.ru,uitleg:s.enl,poyasnenie:s.eru,quiz:!s.noq,svg:s.svg})),' +
  'words:WORDS.map(w=>({nl:w.nl,ru:w.ru,key:w.key,svg:w.img?WI(w.img):""}))};\n' + html.slice(end);
const b = await puppeteer.launch({ executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless: 'new' });
const p = await b.newPage();
const errs = []; p.on('pageerror', (e) => errs.push(e.message));
await p.setContent(html, { waitUntil: 'load' });
const data = await p.evaluate(() => window.__EXPORT);
await b.close();
if (errs.length || !data) throw new Error('page errors: ' + errs.join('; '));
const fix = (s) => s.replace('<svg ', '<svg xmlns="http://www.w3.org/2000/svg" ').replace(/ role="img"/, '');
const words = data.words.map((w) => ({ nl: w.nl, ru: w.ru, ...(w.key ? { key: true } : {}), svg: fix(w.svg) }));
const signs = data.signs.map((s) => ({ ...s, svg: fix(s.svg) }));
if (words.some((w) => !w.svg.startsWith('<svg'))) throw new Error('word without picture');
fs.mkdirSync(root + 'api/data', { recursive: true });
fs.writeFileSync(root + 'api/data/words.json', JSON.stringify(words) + '\n');
fs.writeFileSync(root + 'api/data/signs.json', JSON.stringify(signs) + '\n');
console.log(words.length, 'words,', signs.length, 'signs,', signs.filter((s) => s.quiz).length, 'for quiz');
