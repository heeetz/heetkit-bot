import { expect, test } from '@playwright/test'
import { readFile } from 'node:fs/promises'
import { navigate, server, signIn } from './browser-fixture'

test('transfers an archive through export, cancel, preview and confirmed import', async ({ page }) => {
  await server(page)
  const archive = Buffer.from('synthetic settings archive')
  const archiveBase64 = archive.toString('base64')
  const apply: unknown[] = []
  const exports: unknown[] = []
  let previews = 0
  let failApply = true
  await page.route(/\/v1\/ops\/(export_configuration|preview_configuration_import|apply_configuration_import)$/, async (route) => {
    const name = { export_configuration: 'export', preview_configuration_import: 'preview', apply_configuration_import: 'import' }[
      new URL(route.request().url()).pathname.split('/').at(-1)!]
    const body = route.request().postDataJSON()
    if (name === 'export') {
      exports.push(body)
      return route.fulfill({ json: { ok: true, filename: '../unsafe.zip', archive_base64: archiveBase64 } })
    }
    if (name === 'preview') {
      previews += 1
      expect(body).toEqual({ archive_base64: archiveBase64 })
      return route.fulfill({ json: {
        ok: true, preview_token: 'preview-' + previews, application_version: '1.3.0', format_version: 1,
        channel: '123',
        sections: [
          { name: 'commands', channel: true, incoming_count: 3, current_count: 1, details: ['<script>sample</script>', { code: 'primary', params: { provider: 'openai', model: 'gpt-6-luna', thinking: 'xhigh', search: 'on' } }] },
          { name: 'limits', channel: true, incoming_count: 1, current_count: 0, details: [{ code: 'role_cooldown', params: { role: 'vip', seconds: 15 } }] },
        ],
        effects: ['apply_now'], preserved: ['history'],
      } })
    }
    apply.push(body)
    if (failApply) {
      failApply = false
      return route.fulfill({ json: { ok: false, error: 'Synthetic import failure' } })
    }
    return route.fulfill({ json: { ok: true } })
  })
  await signIn(page)
  await navigate(page, 'Settings')
  const transfer = page.getByRole('region', { name: 'Configuration transfer' })
  const incoming = transfer.getByLabel('Choose ZIP to import')
  await transfer.getByRole('button', { name: 'Export configuration' }).click()
  const exportDialog = page.getByRole('dialog', { name: 'Export configuration' })
  const everything = exportDialog.getByRole('checkbox', { name: 'Everything' })
  await expect(everything).toBeChecked()
  await exportDialog.getByRole('checkbox', { name: 'AI settings' }).press('Space')
  await expect(everything).not.toBeChecked()
  await everything.press('Space')
  await expect(exportDialog.getByRole('checkbox', { name: 'AI settings' })).toBeChecked()
  await everything.press('Space')
  await expect(exportDialog.getByRole('button', { name: 'Export', exact: true })).toBeDisabled()
  await exportDialog.getByRole('checkbox', { name: 'Commands' }).press('Space')
  await exportDialog.getByRole('checkbox', { name: 'Limits' }).press('Space')
  const download = page.waitForEvent('download')
  await exportDialog.getByRole('button', { name: 'Export', exact: true }).click()
  const file = await download
  await expect(exportDialog).toHaveCount(0)
  expect(exports).toEqual([{ channel: expect.any(String), sections: ['commands', 'limits'] }])
  expect(file.suggestedFilename()).toBe('heetkit-configuration.zip')
  expect(await readFile((await file.path())!)).toEqual(archive)

  const upload = (buffer: Buffer) => incoming.setInputFiles({
    name: file.suggestedFilename(), mimeType: 'application/zip', buffer,
  })
  await upload(Buffer.alloc(1024 * 1024 + 1))
  await expect(transfer.getByRole('alert')).toBeVisible()
  expect(previews).toBe(0)

  const preview = page.getByRole('dialog', { name: 'Import configuration' })
  await upload(archive)
  await expect(preview).toBeVisible()
  const commands = preview.getByRole('row', { name: /Commands/ })
  await expect(commands.getByRole('cell', { name: '3', exact: true })).toBeVisible()
  await expect(preview.getByText('<script>sample</script>', { exact: false })).toBeVisible()
  await expect(preview.locator('script')).toHaveCount(0)
  // Coded preview facts are shown in the UI language, not as backend codes.
  await expect(commands).toContainText('Primary: openai / gpt-6-luna, thinking Extra high, search on')
  await expect(preview.getByRole('row', { name: /Limits/ })).toContainText('VIP: 15 s')
  await expect(preview.getByText(/Channel settings are imported into/)).toBeVisible()
  await preview.getByRole('button', { name: 'Cancel import' }).click()
  await expect(preview).toHaveCount(0)
  expect(apply).toEqual([])

  await upload(archive)
  const confirm = preview.getByRole('button', { name: 'Confirm import and reload' })
  await preview.getByRole('checkbox', { name: 'Commands' }).press('Space')
  await confirm.click()
  await expect(preview.getByRole('alert')).toBeVisible()
  await expect(preview).toBeVisible()
  await Promise.all([page.waitForNavigation(), confirm.click()])
  await expect(page.getByRole('heading', { name: 'Dashboard', exact: true })).toBeVisible()
  expect(apply).toEqual(Array(2).fill({ archive_base64: archiveBase64, preview_token: 'preview-2', confirmed: true, sections: ['limits'] }))
})
