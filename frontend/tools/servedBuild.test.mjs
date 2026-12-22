import {test} from 'node:test'
import assert from 'node:assert/strict'
import {mkdtemp, readFile, readdir, rm, writeFile} from 'node:fs/promises'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {build} from 'vite'
import {servedBuild} from './servedBuild.mjs'

test('production rebuild retains previously loaded chunks, failed build preserves index', async t => {
  const root = await mkdtemp(join(tmpdir(), 'guanmai-frontend-'))
  t.after(() => rm(root, {recursive: true, force: true}))
  const dest = join(root, 'dist')
  const compile = () => build({
    root, configFile: false, logLevel: 'silent', plugins: [servedBuild(root)],
    build: {emptyOutDir: true},
  })
  await writeFile(join(root, 'index.html'), '<script type="module" src="/main.js"></script>')
  await writeFile(join(root, 'main.js'), 'window.openChart=()=>import("./chart.js")')
  await writeFile(join(root, 'chart.js'), 'export default "old"')
  await compile()
  const oldPage = await readFile(join(dest, 'index.html'), 'utf8')
  const files = await readdir(join(dest, 'assets'))
  assert.ok(files.some(f => /^chart-.*\.js$/.test(f)))
  const old = await Promise.all(files.map(f => readFile(join(dest, 'assets', f), 'utf8')))
  await writeFile(join(root, 'chart.js'), 'export default "new"')
  await compile()
  const newPage = await readFile(join(dest, 'index.html'), 'utf8')
  assert.notEqual(oldPage, newPage)
  for (const [i,f] of files.entries()) assert.equal(await readFile(join(dest, 'assets', f),'utf8'), old[i])
  await writeFile(join(root, 'main.js'), 'import("./file-that-is-missing.js")')
  await assert.rejects(compile)
  assert.equal(await readFile(join(dest, 'index.html'), 'utf8'), newPage)
})
