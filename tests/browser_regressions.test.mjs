import assert from 'node:assert/strict'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import test from 'node:test'

// Run against the local packaged service. PW_CORE points to an installed playwright-core.
const url = process.env.WB_URL
const enabled = url && process.env.PW_CORE && process.env.CHROME_BIN
const skip = enabled ? false : 'Set WB_URL, PW_CORE and CHROME_BIN for real browser regressions'

async function eventually(check) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (await check()) return
    await delay(100)
  }
  assert.fail('The expected state did not appear within ten seconds')
}

function source(name) {
  return '<!doctype html><html><head><meta charset="utf-8"><title>' + name +
    '</title></head><body><h1>' + name + ' title</h1><p style="color:#087c61">Brand ink</p></body></html>'
}

async function workspace(t) {
  const origin = new URL(url).origin
  assert.equal(new URL(origin).hostname, '127.0.0.1')
  const folder = await mkdtemp(path.join(process.env.WB_FIXTURE_ROOT || tmpdir(), 'wb-regression-'))
  const files = ['A', 'B', 'C']
  const file = name => path.join(folder, name + '.html')
  for (const name of files) await writeFile(file(name), source(name))
  const { chromium } = createRequire(import.meta.url)(process.env.PW_CORE)
  const browser = await chromium.launch({executablePath: process.env.CHROME_BIN, headless: true, args: ['--disable-background-networking', '--no-proxy-server']})
  t.after(async () => {
    await browser.close()
    await rm(folder, {recursive: true, force: true})
  })
  const page = await browser.newPage({viewport: {width: 1680, height: 1000}})
  await page.route('**/*', route => {
    const target = new URL(route.request().url())
    return target.origin === origin || ['about:', 'data:', 'blob:'].includes(target.protocol) ? route.continue() : route.abort()
  })
  page.on('dialog', dialog => dialog.accept())
  const get = selector => page.locator(selector)
  const card = name => get('.board-card[data-file="' + file(name) + '"]')
  const doc = name => card(name).frameLocator('.board-edit')
  const disk = name => readFile(file(name), 'utf8')
  const activate = name => get('.layer-board-title').filter({hasText: name + '.html'}).click()
  async function type(name, value, leave = true) {
    await activate(name)
    await doc(name).locator('h1').dblclick()
    const field = doc(name).locator('[contenteditable="plaintext-only"]')
    await field.fill(value)
    if (leave) await field.press('Tab')
  }
  await page.goto(origin + '/?directory=' + encodeURIComponent(folder))
  if (await get('#file-popover').isHidden()) await get('#file-menu-button').click()
  await get('#directory-input').fill(folder)
  await get('#browse-button').click()
  for (const name of files) await get('#file-list').getByLabel(name + '.html', {exact:true}).check()
  await get('#file-list').getByText('添加选中 HTML 到画布').click()
  await doc('A').locator('h1').waitFor()
  if (!await get('.layer-board-title').first().isVisible()) {
    await get('#tools-button').click()
    await get('[data-panel="layers"]').click()
  }
  return {page, get, card, file, doc, disk, activate, type}
}

test('a shared color stays atomic across a reload while an independent file saves', {skip}, async t => {
  const {page, get, file, doc, disk, type} = await workspace(t)
  await get('#tools-button').click()
  await get('#token-button').click()
  await page.getByLabel('Token 名称').fill('Brand')
  await page.getByRole('button', {name:'新建', exact:true}).click()
  await page.getByLabel('Brand 查看用量').click()
  for (const name of ['A.html', 'B.html']) {
    const usage = get('.usage-list label').filter({hasText:name}).filter({hasText:'Brand ink'}).filter({hasText:'文字颜色'})
    await usage.locator('input').check()
  }
  await page.getByRole('button', {name:'绑定所选'}).click()
  await eventually(async () => [await disk('A'), await disk('B')].every(html => html.includes('--wb-color-')))
  const external = (await disk('A')).replace('A title', 'A external')
  const originalB = await disk('B')
  const field = page.getByLabel('Brand 色值', {exact:true})
  await field.fill('#ac3072')
  await field.press('Enter')
  await writeFile(file('A'), external)
  await get('#save-conflict').waitFor()
  await type('C', 'Independent C')
  await get('#save-button').click()
  await eventually(async () => (await disk('C')).includes('Independent C'))
  await page.reload()
  await get('#save-conflict').waitFor()
  assert.equal(await doc('B').locator('p').evaluate(n => getComputedStyle(n).color), 'rgb(172, 48, 114)')
  assert.equal(await doc('A').locator('h1').innerText(), 'A title')
  assert.equal(await disk('A'), external)
  assert.equal(await disk('B'), originalB)
  assert.equal(await doc('C').locator('h1').innerText(), 'Independent C')
  await page.getByRole('button', {name:'整组使用磁盘版本'}).click()
  await get('#save-conflict').waitFor({state:'hidden'})
  assert.equal(await disk('A'), external)
  assert.equal(await disk('B'), originalB)
})

test('switching files clears the old target and reload recovers in-progress text', {skip}, async t => {
  const {page, get, disk, doc, activate, type} = await workspace(t)
  await activate('A')
  await doc('A').locator('h1').click()
  await activate('B')
  assert.equal(await page.getByLabel('字号', {exact:true}).count(), 0)
  await type('B', 'Unblurred B', false)
  assert.equal(await get('#status').getAttribute('data-state'), 'dirty')
  await page.reload()
  assert.equal(await doc('B').locator('h1').innerText(), 'Unblurred B')
  await eventually(async () => (await disk('B')).includes('Unblurred B'))
  assert.equal(await disk('A'), source('A'))
  await type('B', 'Saved with shortcut', false)
  await doc('B').locator('[contenteditable="plaintext-only"]').press('Control+s')
  await eventually(async () => (await disk('B')).includes('Saved with shortcut'))
  assert(!(await disk('B')).includes('plaintext-only'))
})
