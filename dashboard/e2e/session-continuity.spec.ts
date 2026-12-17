import { expect, test } from './auth-fixture'
import { contextStatus } from '../src/test/mocks/contextFixtures'

test('navigates between recovery-linked sessions using their own recorded history', async ({ page }) => {
  const previous = 'previous-session'
  const current = 'current-session'
  await page.route('**/api/v1/admin/status', (route) => route.fulfill({
    json: { ...contextStatus, session: { id: current } },
  }))
  await page.route('**/api/v1/admin/sessions/*/events*', (route) => route.fulfill({
    json: { items: [], next_cursor: null },
  }))
  await page.route('**/api/v1/admin/sessions/*/configuration', (route) => {
    const id = new URL(route.request().url()).pathname.split('/').at(-2)
    return route.fulfill({
      json: {
        session_id: id, catalogue: { profiles: {}, markets: {} },
        ...(id === previous
          ? { stopped_by_recovery: true, recovery_next_session_id: current }
          : { started_by_recovery: true, recovery_previous_session_id: previous }),
      },
    })
  })
  await page.goto(`/activity?tab=events&session_id=${previous}`)
  await page.getByRole('button', { name: 'Sign in with Google' }).click()
  await expect(page.getByText('Viewing session')).toBeVisible()
  await expect(page.getByText('Stop requested by')).toBeVisible()

  await page.getByRole('link', { name: `View next session ${current}` }).click()
  await expect(page.getByText('Start requested by')).toBeVisible()
  await expect(page).toHaveURL(/session_id=current-session$/)
  await expect(page.getByText('Viewing session')).toHaveCount(0)

  await page.getByRole('link', { name: `View previous session ${previous}` }).click()
  await expect(page.getByText('Stop requested by')).toBeVisible()
  await expect(page).toHaveURL(/session_id=previous-session$/)
})
