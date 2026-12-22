import {mkdir, mkdtemp, readdir, rename, rm} from 'node:fs/promises'
import {basename, dirname, join, resolve} from 'node:path'

async function publishDirectory(source, destination, isRoot = false) {
  await mkdir(destination, {recursive: true})
  for (const entry of await readdir(source, {withFileTypes: true})) {
    if (isRoot && entry.name === 'index.html') continue
    const from = join(source, entry.name)
    const to = join(destination, entry.name)
    if (entry.isDirectory()) await publishDirectory(from, to)
    else await rename(from, to)
  }
  if (isRoot) await rename(join(source, 'index.html'), join(destination, 'index.html'))
}

// A long-lived browser can import any chunk from its original release. Like
// nightly_ui_release.py, publish new assets first and retain old hashed chunks.
export function servedBuild(frontend) {
  const served = join(frontend, 'dist')
  let stage
  return {
    name: 'atomic-served-build',
    apply: 'build',
    async config(config) {
      const requested = resolve(config.root || process.cwd(), config.build?.outDir || 'dist')
      if (requested !== served) return
      const work = join(dirname(served), '.vite')
      await mkdir(work, {recursive: true})
      stage = await mkdtemp(join(work, basename(served) + '-'))
      return {build: {outDir: stage}}
    },
    async writeBundle() {
      if (stage) await publishDirectory(stage, served, true)
    },
    async closeBundle() {
      if (stage) await rm(stage, {recursive: true, force: true})
    },
  }
}
