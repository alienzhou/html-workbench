import { readFile } from 'node:fs/promises'
import path from 'node:path'
import jsTokens from 'js-tokens'

function escapeInlineScript(source) {
  return source.replaceAll(/<\/script/gi, '<\\/script')
}

export async function bundleFrontend(frontendRoot) {
  const [template, workbenchCss, workbenchJs] = await Promise.all([
    readFile(path.join(frontendRoot, 'index.html'), 'utf8'),
    readFile(path.join(frontendRoot, 'workbench.css'), 'utf8'),
    readFile(path.join(frontendRoot, 'workbench.js'), 'utf8'),
  ])
  // Only trim indentation in whitespace tokens. Multiline strings and templates retain their bytes.
  const script = workbenchJs.replace(jsTokens.default, (token) => /^\s+$/.test(token) ? token.replace(/\n[ \t]+/g, '\n') : token)
  const shell = template
    .replace(/^ +(?=<)/gm, '')
    .replace('<link rel="stylesheet" href="/workbench.css">', '<!-- WORKBENCH_CSS_BUNDLE -->')
    .replace('<script type="module" src="/workbench.js"></script>', '<!-- WORKBENCH_JS_BUNDLE -->')
  const markers = ['WORKBENCH_CSS_BUNDLE', 'WORKBENCH_JS_BUNDLE']
  if (!markers.every((marker) => shell.includes(`<!-- ${marker} -->`))) throw new Error('Frontend template is missing a bundle marker')
  return shell
    .replace('<!-- WORKBENCH_CSS_BUNDLE -->', () => `<style data-bundle="workbench">\n${workbenchCss}\n</style>`)
    .replace('<!-- WORKBENCH_JS_BUNDLE -->', () => `<script type="module" data-bundle="workbench">\n${escapeInlineScript(script)}\n</script>`)
}
