#!/usr/bin/env node
/**
 * Sync distributable Summit Design System (p-ui) assets into static/summit/.
 *
 * Usage:
 *   node scripts/sync-p-ui.mjs                 # uses installed summit-design-system, or ../p-ui
 *   node scripts/sync-p-ui.mjs --from ../p-ui  # read-only export from a local p-ui checkout
 *
 * Only distributable files are copied (theme CSS, tokens.json, JetBrainsMono-BoldItalic.ttf,
 * brand SVGs, and licenses). DingTalk JinBuTi and reference wallpapers are never copied.
 */
import { cp, mkdir, readFile, rm, stat, writeFile } from 'node:fs/promises'
import { resolve, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const PROJECT_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const DEST = resolve(PROJECT_ROOT, 'static/summit')
const THEME_FILES = ['tokens.css', 'light.css', 'fonts.css', 'primitives.css', 'shell.css']
const ALLOWED_FONTS = ['JetBrainsMono-BoldItalic.ttf']

async function exists(p) {
  try {
    await stat(p)
    return true
  } catch {
    return false
  }
}

async function exportFromLocalCheckout(srcRoot) {
  const pkgPath = resolve(srcRoot, 'package.json')
  if (!(await exists(pkgPath))) {
    throw new Error(`未找到 package.json：${pkgPath}`)
  }
  const { name, version } = JSON.parse(await readFile(pkgPath, 'utf8'))

  await rm(DEST, { recursive: true, force: true })
  await mkdir(resolve(DEST, 'theme'), { recursive: true })
  await mkdir(resolve(DEST, 'fonts'), { recursive: true })
  await mkdir(resolve(DEST, 'brand'), { recursive: true })
  await mkdir(resolve(DEST, 'licenses'), { recursive: true })

  for (const file of THEME_FILES) {
    let css = await readFile(resolve(srcRoot, 'src/theme', file), 'utf8')
    if (file === 'fonts.css') {
      css = css.replaceAll("url('/fonts/", "url('../fonts/")
    }
    await writeFile(resolve(DEST, 'theme', file), css, 'utf8')
  }

  const tokensSource = await readFile(resolve(srcRoot, 'src/theme/tokens.css'), 'utf8')
  const tokens = Object.fromEntries(
    [...tokensSource.matchAll(/(--s-[\w-]+):\s*([^;]+);/g)].map(([, key, value]) => [
      key,
      value.trim(),
    ]),
  )
  await writeFile(
    resolve(DEST, 'theme/tokens.json'),
    JSON.stringify({ name: 'Summit', version, theme: 'forest', tokens }, null, 2) + '\n',
    'utf8',
  )

  for (const fontFile of ALLOWED_FONTS) {
    const src = resolve(srcRoot, 'public/fonts', fontFile)
    if (await exists(src)) {
      await cp(src, resolve(DEST, 'fonts', fontFile))
    }
  }

  await cp(resolve(srcRoot, 'public/brand'), resolve(DEST, 'brand'), { recursive: true })
  await cp(resolve(srcRoot, 'public/licenses'), resolve(DEST, 'licenses'), { recursive: true })

  const manifest = { name: name || 'summit-design-system', version }
  await writeFile(resolve(DEST, 'version.json'), JSON.stringify(manifest, null, 2) + '\n', 'utf8')
  console.log(`Synced ${manifest.name}@${manifest.version} -> static/summit/ (read-only from checkout)`)
}

function parseFromArg(argv) {
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--from' && argv[i + 1]) {
      return resolve(process.cwd(), argv[i + 1])
    }
    if (argv[i].startsWith('--from=')) {
      return resolve(process.cwd(), argv[i].slice('--from='.length))
    }
  }
  return null
}

async function main() {
  const fromArg = parseFromArg(process.argv.slice(2))
  if (fromArg) {
    await exportFromLocalCheckout(fromArg)
    return
  }

  try {
    const { copySummitAssets } = await import('summit-design-system/tools')
    await rm(DEST, { recursive: true, force: true })
    const { version } = await copySummitAssets(DEST)
    console.log(`Synced summit-design-system@${version} -> static/summit/ (from npm package)`)
    return
  } catch (err) {
    if (err && err.code !== 'ERR_MODULE_NOT_FOUND' && err.code !== 'ERR_PACKAGE_PATH_NOT_EXPORTED') {
      throw err
    }
  }

  const sibling = resolve(PROJECT_ROOT, '../p-ui')
  if (await exists(resolve(sibling, 'package.json'))) {
    await exportFromLocalCheckout(sibling)
    return
  }

  throw new Error(
    '未找到 summit-design-system 包或 ../p-ui 目录。\n' +
      '请先运行 npm install，或使用：node scripts/sync-p-ui.mjs --from <p-ui-dir>',
  )
}

main().catch((err) => {
  console.error(err.message || err)
  process.exit(1)
})
