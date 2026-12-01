import { bundleFrontend } from './bundle-frontend.mjs'
import { chmod, cp, mkdir, rm, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const frontendRoot = path.join(projectRoot, 'service', 'public')
const outputRoot = path.join(projectRoot, 'skill', 'html-workbench')
const outputScripts = path.join(outputRoot, 'scripts')
const outputAssets = path.join(outputRoot, 'assets')

async function main() {
  if (!outputRoot.startsWith(path.join(projectRoot, 'skill') + path.sep)) throw new Error('Unsafe output directory')
  const html = await bundleFrontend(frontendRoot)
  await rm(outputScripts, { recursive: true, force: true })
  await rm(outputAssets, { recursive: true, force: true })
  await mkdir(outputScripts, { recursive: true })
  await mkdir(outputAssets, { recursive: true })
  await cp(path.join(projectRoot, 'service', 'server', 'workbench.py'), path.join(outputScripts, 'workbench.py'))
  await cp(path.join(projectRoot, 'service', 'server', 'validate_html.py'), path.join(outputScripts, 'validate_html.py'))
  await chmod(path.join(outputScripts, 'workbench.py'), 0o755)
  await chmod(path.join(outputScripts, 'validate_html.py'), 0o755)
  await writeFile(path.join(outputAssets, 'workbench.html'), html, 'utf8')
  process.stdout.write(`${JSON.stringify({ ok: true, output: outputRoot, bytes: Buffer.byteLength(html) })}\n`)
}

await main()
