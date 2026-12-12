# Bibliotecas de terceiros (web/vendor)

Copiadas UMA vez do jsDelivr (espelho do npm) em 2026-11-11, com o OK do dono. A tela NÃO chama CDN em tempo de execução: tudo é servido por este servidor, então funciona offline. Versões com mais de 2 semanas de publicação.

Para atualizar: baixar a nova versão do mesmo caminho, trocar o arquivo, atualizar esta tabela (versão e SHA-256) e rodar `python -m pytest tests/test_web_static.py`, que confere versão e hash anotados.

| Arquivo | Pacote | Versão | Licença (SPDX) | SHA-256 | Origem | Obs. |
|---|---|---|---|---|---|---|
| `markdown-it.min.js` | markdown-it | 15.0.3 | MIT (`LICENSE-markdown-it.txt`) | `391f2aa638e75e6c7859d0a5c5650ef0956722a45998f17e05b83bc655778e1e` | https://cdn.jsdelivr.net/npm/markdown-it@15.0.3/dist/browser/markdown-it.umd.min.js | build UMD minificado (global `markdownit`); publicado em 2026-10-16 |
| `purify.min.js` | dompurify | 3.4.17 | MPL-2.0 OR Apache-2.0 (`LICENSE-dompurify.txt`) | `cd37898f9782adf54820c413191b5691803f0f137c799d6edcfd38523b4c2c31` | https://cdn.jsdelivr.net/npm/dompurify@3.4.17/dist/purify.min.js | global `DOMPurify`; publicado em 2026-10-12 |
| `highlight.min.js` | @highlightjs/cdn-assets (highlight.js) | 11.12.0 | BSD-3-Clause (`LICENSE-highlight.js.txt`) | `8ab71eb09c51f501e5e25157d9cff100e46cc29bcbfc744d0b746d451fca7f53` | https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.12.0/highlight.min.js | bundle "common" (38 linguagens: python, javascript, typescript, json, yaml, bash, css, xml/html, markdown, ini/toml, sql, diff...); publicado em 2026-08-12 |
| `powershell.min.js` | @highlightjs/cdn-assets (highlight.js) | 11.12.0 | BSD-3-Clause (`LICENSE-highlight.js.txt`) | `fc298b3e0db362e531e6d58988b7a78f83da19df6b5d74db75bc961b2bfbfd3d` | https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.12.0/languages/powershell.min.js | linguagem extra (não vem no bundle common) |
| `github.min.css` | @highlightjs/cdn-assets (highlight.js) | 11.12.0 | BSD-3-Clause (`LICENSE-highlight.js.txt`) | `3a9a5def8b9c311e5ae43abde85c63133185eed4f0d9f67fea4b00a8308cf066` | https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.12.0/styles/github.min.css | tema claro (usado com prefers-color-scheme: light) |
| `github-dark.min.css` | @highlightjs/cdn-assets (highlight.js) | 11.12.0 | BSD-3-Clause (`LICENSE-highlight.js.txt`) | `9f208d022102b1d0c7aebfecd8e42ca7997d5de636649d2b31ea63093d809019` | https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.12.0/styles/github-dark.min.css | tema escuro (usado com prefers-color-scheme: dark) |
| `diff.min.js` | diff (jsdiff) | 5.2.0 | BSD-3-Clause (`LICENSE-jsdiff.txt`) | `c9bd9f7442db093c796b51b62ae199b619c158fd761a4ca9ac85da58a8024b8c` | https://cdn.jsdelivr.net/npm/diff@5.2.0/dist/diff.min.js | build UMD minificado (global `Diff`; usado só no "Comparar" e na linha do tempo do botão direito, Épico 09); publicado em 2024-02-12 |

## Textos de licença

- `LICENSE-markdown-it.txt` — SHA-256 `792c48c5a849a15fdf9e37e8bcf9e6d1dd13b32b46c642a748a0a46a9919d473`
- `LICENSE-dompurify.txt` — SHA-256 `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30`
- `LICENSE-highlight.js.txt` — SHA-256 `6c081431591d9df696c82dc598fe1423765b8a299b200ed00b281afd0f64c490`
- `LICENSE-jsdiff.txt` — SHA-256 `eda81a415869e67809f6a9f3fd6056062cb83a462118e07eec5e92b2e0c40ce9`

O DOMPurify é licenciado em dupla (MPL-2.0 OU Apache-2.0); o arquivo guardado é o texto da Apache-2.0 distribuído com o pacote. Os cabeçalhos `/*! ... */` dos arquivos `.min.js` foram mantidos.
