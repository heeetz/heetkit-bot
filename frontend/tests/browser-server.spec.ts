import { expect, test } from '@playwright/test'
import { spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import { mkdir, mkdtemp, readFile } from 'node:fs/promises'
import { createServer } from 'node:net'
import { join, resolve } from 'node:path'
import { openSection } from './browser-fixture'

for (const host of ['127.0.0.1', '127.0.0.2']) {
  test(`production browser with unrelated cookies signs in and persists edits at ${host}`, async ({ page, context }) => {
    test.setTimeout(60000)
    const repository = resolve(process.cwd(), '..')
    await mkdir(join(repository, 'build'), { recursive: true })
    const profile = await mkdtemp(join(repository, 'build', 'test-b5-browser-'))
    const port = await new Promise<number>((resolvePort, reject) => {
      const socket = createServer()
      socket.once('error', reject)
      socket.listen(0, host, () => {
        const address = socket.address()
        if (!address || typeof address === 'string') return reject(new Error('No test port available.'))
        socket.close((error) => error ? reject(error) : resolvePort(address.port))
      })
    })
    const virtualPython = join(repository, process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python')
    const python = process.env.HEETKIT_TEST_PYTHON || (existsSync(virtualPython) ? virtualPython : 'python')
    const child = spawn(python, ['tests/fixtures/management_browser.py', profile, String(port), host], { cwd: repository, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })
    let output = ''
    const exited = new Promise<void>((resolveExit) => { child.once('exit', () => resolveExit()) })
    try {
      await new Promise<void>((ready, reject) => {
        const deadline = setTimeout(() => reject(new Error(`Synthetic management server startup timed out: ${output.slice(-1000)}`)), 20000)
        const cleanup = () => clearTimeout(deadline)
        child.once('error', (error) => { cleanup(); reject(error) })
        child.once('exit', (code) => { cleanup(); reject(new Error(`Synthetic management server exited (${code}): ${output.slice(-1000)}`)) })
        child.stderr.on('data', (data: Buffer) => { output += data.toString() })
        child.stdout.on('data', (data: Buffer) => {
          output += data.toString()
          if (output.includes('SYNTHETIC_MANAGEMENT_READY')) { cleanup(); ready() }
        })
      })
      const errors: string[] = []
      page.on('pageerror', (error) => errors.push(error.message))
      // Cookies are scoped to hosts, not ports: simulate another local service.
      await context.addCookies([{ name: 'unrelated', value: 'local-service-cookie', url: `http://${host}:1/` }])
      const url = `http://${host}:${port}/`
      const response = await page.goto(url)
      expect(response?.status()).toBe(200)
      expect(await response!.request().headerValue('cookie')).toContain('unrelated=local-service-cookie')
      expect(response?.headers()['content-security-policy']).toContain("default-src 'none'")
      const loginResponse = page.waitForResponse((reply) => reply.url() === url + 'v1/session')
      await page.getByLabel('Administrator token').fill('synthetic_management_token_' + 'x'.repeat(32))
      await page.getByRole('button', { name: 'Sign in', exact: true }).click()
      expect(await (await loginResponse).request().headerValue('cookie')).toBeNull()
      await expect(page.getByRole('heading', { name: 'Dashboard', exact: true })).toBeVisible()
      // Bundled Inter (Latin and Cyrillic) loads from the panel under its CSP, not from system fonts.
      expect(await page.evaluate(async () => (await document.fonts.load('14px "Inter Variable"', 'Inter Привіт')).length)).toBeGreaterThanOrEqual(2)
      // Pages load on first visit; a page file missing after an update offers a reload.
      const pageScripts = () => page.evaluate(() => performance.getEntriesByType('resource').map((entry) => entry.name).filter((name) => /Page-[\w-]+\.js$/.test(name)))
      expect(await pageScripts()).toEqual([])
      await page.route(/\/assets\/AboutPage-[\w-]+\.js$/, (route) => route.fulfill({ status: 404 }))
      await page.getByRole('button', { name: 'About', exact: true }).click()
      await expect(page.getByRole('alert').getByRole('button', { name: 'Reload panel', exact: true })).toBeVisible()
      await page.unroute(/\/assets\/AboutPage-[\w-]+\.js$/)
      await page.getByRole('button', { name: 'Dashboard', exact: true }).click()
      const mode = page.getByRole('combobox', { name: 'Operation mode', exact: true })
      await expect(mode).toHaveText('Manual')
      await mode.click()
      await page.getByRole('option', { name: 'Disabled', exact: true }).click()
      await expect(mode).toHaveText('Disabled')
      expect(JSON.parse(await readFile(join(profile, 'config', 'config.json'), 'utf8')).app.startup.operation_mode).toBe('disabled')
      await expect(page.getByRole('button', { name: 'Start', exact: true })).toHaveCount(0)
      // The tab session resumes after reload without the token.
      await page.reload()
      await expect(mode).toHaveText('Disabled')
      await mode.click()
      await page.getByRole('option', { name: 'Manual', exact: true }).click()
      await page.getByRole('button', { name: 'Start', exact: true }).click()
      await expect(page.getByRole('heading', { name: 'Connected', exact: true })).toBeVisible()
      await page.getByRole('button', { name: 'Stop', exact: true }).click()
      await expect(page.getByRole('heading', { name: 'Stopped', exact: true }).first()).toBeVisible()
      // Stop is a saved manual stop that keeps the selected mode.
      expect(JSON.parse(await readFile(join(profile, 'config', 'config.json'), 'utf8')).app.startup).toMatchObject({ operation_mode: 'manual', paused: true })
      await page.getByRole('button', { name: 'Filters', exact: true }).click()
      await page.getByRole('button', { name: 'Edit filters', exact: true }).click()
      const words = page.locator('#filters-words textarea')
      await words.fill('real browser saved rule')
      const selectSet = async (key: string) => {
        const response = await context.request.post(url + 'v1/ops/select_command_set', {
          headers: { Authorization: 'Bearer synthetic_management_token_' + 'x'.repeat(32) }, data: { key },
        })
        expect(response.ok()).toBe(true)
      }
      await selectSet('300')
      await page.waitForResponse(async (reply) => reply.url().endsWith('/v1/ops/get_snapshot')
        && (await reply.json()).status.command_set === '300')
      const rejected = page.waitForResponse('**/v1/ops/save_filters')
      await page.getByRole('button', { name: 'Save filters', exact: true }).click()
      expect((await (await rejected).json()).error_code).toBe('management.command_set_changed')
      await expect(page.getByRole('dialog').getByRole('alert')).toBeVisible()
      await expect(words).toHaveValue('real browser saved rule')
      await selectSet('200')
      await page.getByRole('button', { name: 'Save filters', exact: true }).click()
      await expect(page.getByRole('status').filter({ has: page.getByRole('button', { name: 'Dismiss message' }) })).toBeVisible()
      expect(await readFile(join(profile, 'config', 'channels', '200', 'filters', 'blocked_words.txt'), 'utf8')).toContain('real browser saved rule')
      await page.reload()
      await page.getByRole('button', { name: 'Filters', exact: true }).click()
      await page.getByRole('button', { name: 'Edit filters', exact: true }).click()
      await expect(page.locator('#filters-words textarea')).toHaveValue('real browser saved rule')
      await page.getByRole('dialog', { name: 'Edit filters', exact: true }).getByRole('button', { name: 'Close editor' }).click()

      await page.getByRole('button', { name: 'Settings', exact: true }).click()
      const target = page.locator('#twitch-settings')
      await openSection(target.getByRole('button', { name: 'Connection settings', exact: true }))
      await target.getByRole('combobox', { name: 'Saved channel', exact: true }).click()
      await page.getByRole('option', { name: 'New saved channel', exact: true }).click()
      await target.getByLabel('Target channel login', { exact: true }).fill('otherchannel')
      await target.getByLabel('Target channel user ID', { exact: true }).fill('300')
      await target.getByLabel('Saved channel name', { exact: true }).fill('Other channel')
      await target.getByRole('button', { name: 'Save new channel', exact: true }).click()
      await expect(page.getByRole('status').filter({ has: page.getByRole('button', { name: 'Dismiss message' }) })).toBeVisible()
      let settings = JSON.parse(await readFile(join(profile, 'config', 'config.json'), 'utf8')).app
      expect(settings.twitch.presets).toHaveLength(1)
      expect(settings.twitch.channel).not.toBe('otherchannel')
      await target.getByLabel('Saved channel name', { exact: true }).fill('Renamed channel')
      await target.getByRole('button', { name: 'Update saved channel', exact: true }).click()
      await expect(target.getByRole('combobox', { name: 'Saved channel', exact: true })).toContainText('Renamed channel')
      await target.getByLabel('Saved channel name', { exact: true }).fill('Unsaved rename')
      await page.getByRole('button', { name: 'Dashboard', exact: true }).click()
      await page.getByRole('button', { name: 'Settings', exact: true }).click()
      await expect(target.getByLabel('Saved channel name', { exact: true })).toHaveValue('Unsaved rename')
      await target.getByRole('button', { name: 'Discard Twitch edits', exact: true }).click()
      await page.getByRole('dialog').getByRole('button', { name: 'Discard changes', exact: true }).click()
      await target.getByRole('combobox', { name: 'Saved channel', exact: true }).click()
      await page.getByRole('option', { name: 'Renamed channel', exact: true }).click()
      await expect(target.getByRole('button', { name: 'Switch to saved channel', exact: true })).toBeEnabled()
      await target.getByRole('button', { name: 'Switch to saved channel', exact: true }).click()
      await page.getByRole('dialog').getByRole('button', { name: 'Switch to saved channel', exact: true }).click()
      await expect(page.getByRole('status').filter({ has: page.getByRole('button', { name: 'Dismiss message' }) })).toBeVisible()
      settings = JSON.parse(await readFile(join(profile, 'config', 'config.json'), 'utf8')).app
      expect(settings.twitch.channel).toBe('otherchannel')
      expect(settings.startup.operation_mode).toBe('manual')
      expect(await readFile(join(profile, 'auth', 'twitchio_tokens.json'), 'utf8')).toContain('synthetic-refresh')
      await page.reload()
      await page.getByRole('button', { name: 'Settings', exact: true }).click()
      await openSection(target.getByRole('button', { name: 'Connection settings', exact: true }))
      await expect(target.getByRole('combobox', { name: 'Saved channel', exact: true })).toContainText('Renamed channel (active)')
      await expect(target.getByLabel('Target channel login', { exact: true })).toHaveValue('otherchannel')
      await target.getByRole('button', { name: 'Delete saved channel', exact: true }).click()
      await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click()
      await expect(page.getByRole('status').filter({ has: page.getByRole('button', { name: 'Dismiss message' }) })).toBeVisible()
      settings = JSON.parse(await readFile(join(profile, 'config', 'config.json'), 'utf8')).app
      expect(settings.twitch.presets).toHaveLength(0)
      expect(settings.twitch.channel).toBe('otherchannel')
      const transfer = page.getByRole('region', { name: 'Configuration transfer' })
      // The connected channel changed above; export the first channel's settings into it.
      await transfer.getByRole('button', { name: 'Export configuration', exact: true }).click()
      const exportDialog = page.getByRole('dialog', { name: 'Export configuration' })
      await exportDialog.getByRole('combobox', { name: 'Channel', exact: true }).click()
      await page.getByRole('option', { name: 'Channel ID 200', exact: true }).click()
      const downloadPromise = page.waitForEvent('download')
      await exportDialog.getByRole('button', { name: 'Export', exact: true }).click()
      const download = await downloadPromise
      const downloadPath = await download.path()
      expect(downloadPath).not.toBeNull()
      const exportedArchive = await readFile(downloadPath!)
      expect(exportedArchive.byteLength).toBeGreaterThan(0)
      await transfer.locator('input[type="file"]').setInputFiles({
        name: download.suggestedFilename(), mimeType: 'application/zip', buffer: exportedArchive,
      })
      const importDialog = page.getByRole('dialog', { name: 'Import configuration' })
      await expect(importDialog.getByRole('checkbox', { name: 'Filters' })).toBeChecked()
      await Promise.all([
        page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
        importDialog.getByRole('button', { name: 'Confirm import and reload', exact: true }).click(),
      ])
      await expect(page.getByRole('heading', { name: 'Dashboard', exact: true })).toBeVisible()
      await page.getByRole('button', { name: 'Filters', exact: true }).click()
      await page.getByRole('button', { name: 'Edit filters', exact: true }).click()
      await expect(page.locator('#filters-words textarea')).toHaveValue('real browser saved rule')
      await page.getByRole('dialog', { name: 'Edit filters', exact: true }).getByRole('button', { name: 'Close editor' }).click()
      expect(errors).toEqual([])
      const ended = page.waitForResponse('**/v1/session/logout_all')
      await page.getByRole('button', { name: 'Sign out on all devices', exact: true }).click()
      expect((await ended).ok()).toBe(true)
      await expect(page.getByRole('heading', { name: 'Sign in to server' })).toBeVisible()
      expect((await context.cookies(url)).find((cookie) => cookie.name === 'unrelated')?.value).toBe('local-service-cookie')
      expect((await context.request.get(url + 'v1/status')).status()).toBe(401)
    } finally {
      child.kill()
      await Promise.race([exited, new Promise<void>((done) => setTimeout(done, 3000))])
    }
  })
}
