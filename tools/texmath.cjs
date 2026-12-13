// 批量把 LaTeX 公式转成 MathML 或 SVG（MathJax 3）。
// 用法：node texmath.cjs mathml|svg  < [{"tex":"...","display":true}, ...]  > [{"ok":true,...}, ...]
const { mathjax } = require('mathjax-full/js/mathjax.js');
const { TeX } = require('mathjax-full/js/input/tex.js');
const { SVG } = require('mathjax-full/js/output/svg.js');
const { liteAdaptor } = require('mathjax-full/js/adaptors/liteAdaptor.js');
const { RegisterHTMLHandler } = require('mathjax-full/js/handlers/html.js');
const { AllPackages } = require('mathjax-full/js/input/tex/AllPackages.js');
const { SerializedMmlVisitor } = require('mathjax-full/js/core/MmlTree/SerializedMmlVisitor.js');
const { STATE } = require('mathjax-full/js/core/MathItem.js');

const format = process.argv[2] === 'svg' ? 'svg' : 'mathml';
const adaptor = liteAdaptor();
RegisterHTMLHandler(adaptor);
const packages = AllPackages.filter((p) => p !== 'bussproofs' && p !== 'physics');
const tex = new TeX({ packages, formatError: (jax, err) => { throw err; } });
const svg = new SVG({ fontCache: 'none' });
const doc = mathjax.document('', { InputJax: tex, OutputJax: svg });
const visitor = new SerializedMmlVisitor();

function convert(item) {
  const display = !!item.display;
  if (format === 'svg') {
    const node = doc.convert(item.tex, { display, em: 16, ex: 8, containerWidth: 1280 });
    const el = adaptor.firstChild(node);
    const style = adaptor.getAttribute(el, 'style') || '';
    const m = /vertical-align:\s*([-\d.]+ex)/.exec(style);
    const out = {
      ok: true,
      width: adaptor.getAttribute(el, 'width'),
      height: adaptor.getAttribute(el, 'height'),
      valign: m ? m[1] : '0',
    };
    adaptor.removeAttribute(el, 'style');
    adaptor.removeAttribute(el, 'focusable');
    adaptor.removeAttribute(el, 'role');
    out.svg = '<?xml version="1.0" encoding="utf-8"?>\n' + adaptor.outerHTML(el);
    return out;
  }
  const mml = doc.convert(item.tex, { display, end: STATE.CONVERT });
  return { ok: true, mathml: visitor.visitTree(mml) };
}

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (c) => { input += c; });
process.stdin.on('end', () => {
  const items = JSON.parse(input);
  const results = items.map((item) => {
    try {
      return convert(item);
    } catch (e) {
      return { ok: false, error: String((e && e.message) || e) };
    }
  });
  process.stdout.write(JSON.stringify(results));
});
