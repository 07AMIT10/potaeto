# Vendored offline libraries for the paper explainer artifact

Every file in this directory is copied from an upstream npm package and
inlined into the compiled single-file HTML explainer at build time. The
artifact never loads a CDN, external stylesheet, external font, or network
resource at runtime.

| Package | Version | Vendored file(s) | License | Upstream |
| --- | --- | --- | --- | --- |
| KaTeX | 0.16.11 | `katex/katex.min.js`, `katex/katex.min.css`, `katex/fonts/*.woff2` | MIT | https://www.npmjs.com/package/katex |
| Chart.js | 4.4.7 | `chart.umd.min.js` (upstream `dist/chart.umd.js`) | MIT | https://www.npmjs.com/package/chart.js |
| @dagrejs/dagre | 1.1.4 | `dagre.min.js` | MIT | https://www.npmjs.com/package/@dagrejs/dagre |
| panzoom | 9.4.3 | `panzoom.min.js` | MIT | https://www.npmjs.com/package/panzoom |
| roughjs | 4.6.6 | `rough.js` (retained for reference; no longer inlined in compiled artifacts) | MIT | https://www.npmjs.com/package/roughjs |

Upstream license texts are kept verbatim in `licenses/`:

- `licenses/KaTeX-LICENSE.txt`
- `licenses/Chart.js-LICENSE.md`
- `licenses/dagre-LICENSE.txt`
- `licenses/panzoom-LICENSE.txt`
- `licenses/rough-LICENSE.txt`

Only the WOFF2 font files are kept for KaTeX; at compile time each font is
embedded as a `data:font/woff2;base64,...` source inside `@font-face` and the
original `url(fonts/...)` references are removed so the artifact stays
strictly offline (`font-src data:`).

Global names exposed by the inlined vendored UMD bundles when loaded:
`katex`, `Chart`, `dagre`, `panzoom`. (`rough.js` is kept on disk for reference but omitted from compiled artifacts to save ~28 KB.)
