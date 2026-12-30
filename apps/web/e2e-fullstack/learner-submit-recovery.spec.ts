import { expect, test, type Page } from './qa-test'
import { signIn } from '../e2e-live/capacity-helpers'
import { fault } from './fixture-faults'

const admin = '/api/v2/admin/assessment'
const learner = '/api/v2/assessment'
const studentId = 'REC357'
const answer = { optionId: 'option-a' }
const receipt = {
  status: 'submitted', needsGrading: false, anonymousAggregateOnly: false, requiredMissing: [],
}

async function teacherFixture(teacher: Page) {
  await signIn(teacher, process.env.PATHLAB_E2E_USERNAME!, process.env.PATHLAB_E2E_PASSWORD!)
  const session = await teacher.request.get('/api/v1/auth/session')
  expect(session.status()).toBe(200)
  const headers = { 'X-CSRF-Token': (await session.json()).csrfToken }
  async function post(path: string, data?: object) {
    const response = await teacher.request.post(admin + path, { headers, data })
    expect(response.ok(), path + ' returned ' + response.status()).toBe(true)
    return response.json()
  }
  const cohort = await post('/classes', { name: 'Synthetic recovery' })
  const roster = '/classes/' + cohort.id + '/import'
  const rows = 'student_id,first_name\n' + studentId + ',Synthetic'
  const { checksum } = await post(roster + '/preview', { rows })
  expect(await post(roster + '/commit', { rows, checksum })).toEqual({ created: 1 })
  return { post, cohortId: cohort.id }
}

async function teacherRecord(teacher: Page, administrationId: string, attemptId: string) {
  const result = await teacher.request.get(admin + '/administrations/' + administrationId + '/results')
  expect(result.status()).toBe(200)
  const { administration, individuals } = await result.json()
  expect(administration.id).toBe(administrationId)
  expect(individuals.total).toBe(1)
  expect(individuals.items).toHaveLength(1)
  expect(individuals.items[0]).toMatchObject({
    studentId, attemptId, status: 'graded', scoreVersion: 1, points: '1.000', maximumPoints: '1.000',
  })
  expect(individuals.items[0].responses).toEqual({ 'item-1': answer })
  return individuals.items[0]
}

type Fault = 'drop' | 'stall' | 'wrong attempt' | 'wrong assessment'

async function submit(student: Page, teacher: Page, administrationId: string, publicId: string, mode: Fault) {
  await student.goto('/assessment/' + publicId)
  await student.getByLabel('Access code', { exact: true }).fill('quiz-code')
  await student.getByRole('combobox', { name: 'Find your roster record' }).fill(studentId)
  await student.getByRole('option').filter({ hasText: studentId }).getByRole('button').click()
  const started = student.waitForResponse('**' + learner + '/attempts')
  await student.getByRole('button', { name: 'Begin assessment' }).click()
  const { id } = await (await started).json()
  expect(id).toBeTruthy()
  await student.getByRole('radio', { name: 'Synthetic A' }).check()
  await expect(student.getByText(/ · Saved$/)).toBeVisible()
  const send = student.getByRole('button', { name: 'Submit assessment', exact: true })
  const confirmed = student.getByRole('heading', { name: 'Assessment submitted' })
  await send.click()
  await expect(student.getByRole('heading', { name: 'Review before submitting' })).toBeVisible()

  const keys: string[] = []
  let statusReads = 0
  let committed: unknown
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  await student.route('**' + learner + '/attempts/*/submit', async route => {
    const request = route.request()
    expect(request.method()).toBe('POST')
    expect(new URL(request.url()).pathname).toBe(learner + '/attempts/' + id + '/submit')
    const first = keys.length === 0
    keys.push(request.headers()['idempotency-key'])
    const response = await route.fetch({ maxRetries: 0 })
    expect(response.status()).toBe(200)
    expect(await response.json()).toEqual(receipt)
    if (!first) return route.fulfill({ response })

    // An independent teacher read must see the real commit before we lose the reply.
    committed = await teacherRecord(teacher, administrationId, id)
    if (mode === 'stall') await pending
    return route.abort('connectionreset')
  })
  await student.route('**' + learner + '/session', async route => {
    if (++statusReads > 1) return route.continue()
    expect(committed).toBeDefined()
    const response = await route.fetch({ maxRetries: 0 })
    expect(response.status()).toBe(200)
    const session = await response.json()
    expect(session.publicId).toBe(publicId)
    expect(session.attempt).toMatchObject({ id, status: 'submitted' })
    if (mode === 'drop') return route.fulfill({ response })
    if (mode === 'stall') {
      // Both deadlines must expire without any acknowledgement reaching the page.
      await pending
      return route.abort('connectionreset')
    }
    if (mode === 'wrong attempt') session.attempt.id = 'other-attempt'
    else session.publicId = 'other-assessment'
    return route.fulfill({ response, json: session })
  })

  const key = 'final-submit:' + id
  try {
    await send.press('Enter')
    if (mode === 'stall') {
      await expect.poll(() => committed).toBeDefined()
      await expect(send).toBeDisabled()
      await expect(student.getByRole('button', { name: 'Back' })).toBeDisabled()
      await expect(confirmed).toHaveCount(0)
    }
    if (mode !== 'drop') {
      await expect(student.getByRole('alert')).toContainText('could not confirm', { timeout: 25_000 })
      await expect(confirmed).toHaveCount(0)
      expect(keys).toEqual([key])
      expect(statusReads).toBe(1)
      await student.getByRole('button', { name: 'Retry submission' }).press('Enter')
    }
    await expect(confirmed).toBeVisible()
    expect(statusReads).toBe(1)
    expect(await teacherRecord(teacher, administrationId, id)).toEqual(committed)
  } finally { release() }

  await student.reload()
  await expect(confirmed).toBeVisible()
  expect(keys).toEqual(mode === 'drop' ? [key] : [key, key])
  expect(await teacherRecord(teacher, administrationId, id)).toEqual(committed)
}

test('learner submission recovery after a committed reply is lost or stalled', async ({ page, browser, baseURL }) => {
  const { post, cohortId } = await teacherFixture(page)
  for (const mode of ['drop', 'stall', 'wrong attempt', 'wrong assessment'] as const) {
    await test.step(mode, async () => {
      if (mode !== 'drop') fault('expire-assessment-cooldown')
      const title = 'Synthetic submission ' + mode
      const document = {
        title, settings: {},
        items: [{
          id: 'item-1', type: 'multiple-choice', prompt: 'Choose a synthetic answer', required: true,
          points: '1', answerKey: { optionIds: ['option-a'] },
          options: [{ id: 'option-a', label: 'Synthetic A' }, { id: 'option-b', label: 'Synthetic B' }],
        }],
      }
      const draft = await post('/drafts', { title, document })
      const { administrationId, publicId } = await post('/drafts/' + draft.id + '/publish', {
        mode: 'quiz', cohortId, accessCode: 'quiz-code', durationSeconds: 3600, maxAttempts: 1,
        releasePolicy: { timing: 'manual' },
      })
      const path = '/administrations/' + administrationId
      expect((await post(path + '/open')).status).toBe('open')
      const viewport = { width: mode === 'stall' ? 390 : 1280, height: 844 }
      const context = await browser.newContext({ baseURL, viewport })
      try {
        await submit(await context.newPage(), page, administrationId, publicId, mode)
        await page.goto('/admin/assessments/' + draft.id + '?tab=responses')
        await expect(page.getByText('1 of 1 learners completed', { exact: true })).toBeVisible()
        await page.getByRole('button', { name: 'Individuals', exact: true }).click()
        const individual = page.getByRole('region', { name: 'Individual response' })
        await expect(individual.getByText('Synthetic A', { exact: true })).toBeVisible()
        await expect(individual.getByText('1 / 1', { exact: true })).toBeVisible()
      } finally {
        await context.close()
        expect((await post(path + '/close')).status).toBe('closed')
      }
    })
  }
})
