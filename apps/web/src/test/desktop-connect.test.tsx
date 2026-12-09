import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { DesktopConnectPage } from '../pages/DesktopConnectPage'
import { AdminPage } from '../pages/AdminPage'
import { ThemeProvider } from '../theme/ThemeProvider'

function renderPage(code: string) {
  return render(
    <MemoryRouter
      initialEntries={[`/admin/connect?code=${encodeURIComponent(code)}`]}
    >
      <DesktopConnectPage />
    </MemoryRouter>,
  )
}

const sessionPath = '/api/v1/auth/session'
const approvalPath = '/api/v1/desktop/pairings/approve'
const approvalName = 'Approve this Forge device'

function signedIn() {
  return Response.json({ csrfToken: 'synthetic-csrf' })
}

function mockApproval(approve: () => Response | Promise<Response>) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    if (input === sessionPath) return signedIn()
    expect(input).toBe(approvalPath)
    return approve()
  })
}

beforeEach(() => {
  vi.stubGlobal('matchMedia', vi.fn((query: string) => ({
    matches: false, media: query, onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  })))
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  sessionStorage.clear()
})

it('checks the session before offering explicit approval for a normalized code', async () => {
  let resolve!: (response: Response) => void
  const request = vi.spyOn(globalThis, 'fetch').mockImplementation(() => new Promise<Response>((done) => { resolve = done }))
  renderPage('abcd-efgh')

  expect(screen.getByText('ABCD-EFGH')).toBeVisible()
  expect(screen.getByRole('status')).toHaveTextContent('Checking your Viewer session')
  expect(screen.queryByRole('button', { name: approvalName })).not.toBeInTheDocument()
  await act(async () => { resolve(signedIn()) })
  expect(await screen.findByRole('button', { name: approvalName })).toBeEnabled()
  expect(request.mock.calls.map(([input]) => input)).toEqual([sessionPath])
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})

it('rejects an invalid pairing code before making a request', async () => {
  const request = vi.spyOn(globalThis, 'fetch')
  renderPage('ABCD-10IO')

  expect(screen.getByRole('alert')).toHaveTextContent(
    'This pairing code is invalid, expired, or already used.',
  )
  expect(screen.queryByRole('button', { name: approvalName })).not.toBeInTheDocument()
  expect(request).not.toHaveBeenCalled()
})

it('approves the code through the existing desktop API and shows completion', async () => {
  const request = mockApproval(() => new Response(null, { status: 204 }))
  renderPage('ABCD-EFGH')

  await userEvent.click(await screen.findByRole('button', { name: approvalName }))

  expect(await screen.findByRole('status')).toHaveTextContent('Forge connected')
  const [input, init] = request.mock.calls[1] ?? []
  expect(request).toHaveBeenCalledTimes(2)
  expect(input).toBe(approvalPath)
  expect(init?.method).toBe('POST')
  expect(new Headers(init?.headers).get('X-CSRF-Token')).toBe('synthetic-csrf')
  expect(JSON.parse(String(init?.body))).toEqual({ userCode: 'ABCD-EFGH' })
})

it('offers sign-in up front even with a stale CSRF token', async () => {
  sessionStorage.setItem('pathlab-csrf', 'stale-token')
  const request = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(null, { status: 401 }))
  renderPage('ABCD-EFGH')

  expect(await screen.findByRole('link', { name: 'Sign in to Viewer' })).toHaveAttribute(
    'href', '/admin?returnTo=%2Fadmin%2Fconnect%3Fcode%3DABCD-EFGH',
  )
  expect(screen.queryByRole('button', { name: approvalName })).not.toBeInTheDocument()
  expect(request.mock.calls.map(([input]) => input)).toEqual([sessionPath])
})

it('returns to sign-in if the session expires before approval', async () => {
  mockApproval(() => new Response(null, { status: 401 }))
  renderPage('ABCD-EFGH')

  await userEvent.click(await screen.findByRole('button', { name: approvalName }))
  expect(await screen.findByRole('link', { name: 'Sign in to Viewer' })).toBeVisible()
  expect(screen.queryByRole('button', { name: approvalName })).not.toBeInTheDocument()
})

it('lets the user retry a failed session check without submitting approval', async () => {
  const request = vi.spyOn(globalThis, 'fetch')
    .mockRejectedValueOnce(new TypeError('Network unavailable'))
    .mockImplementation(async () => signedIn())
  renderPage('ABCD-EFGH')

  expect(await screen.findByRole('alert')).toHaveTextContent('Could not check your Viewer session')
  await userEvent.click(screen.getByRole('button', { name: 'Retry session check' }))
  expect(await screen.findByRole('button', { name: approvalName })).toBeEnabled()
  expect(request.mock.calls.map(([input]) => input)).toEqual([sessionPath, sessionPath])
})

function CodeNavigation() {
  const navigate = useNavigate()
  return <><DesktopConnectPage /><button onClick={() => navigate('/admin/connect?code=JKLM-NPQR')}>Change code</button></>
}

it.each([204, 400])('resets completed approval state when the query code changes (%s)', async (status) => {
  mockApproval(() => new Response(null, { status }))
  render(<MemoryRouter initialEntries={['/admin/connect?code=ABCD-EFGH']}><CodeNavigation /></MemoryRouter>)
  await userEvent.click(await screen.findByRole('button', { name: approvalName }))
  await screen.findByRole(status === 204 ? 'status' : 'alert')
  fireEvent.click(screen.getByRole('button', {name: 'Change code'}))
  expect(screen.getByText('JKLM-NPQR')).toBeVisible()
  expect(await screen.findByRole('button', { name: approvalName })).toBeEnabled()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})

it('ignores an old pending approval after changing the query code', async () => {
  let resolve!: (response: Response) => void
  mockApproval(() => new Promise<Response>((done) => { resolve = done }))
  render(<MemoryRouter initialEntries={['/admin/connect?code=ABCD-EFGH']}><CodeNavigation /></MemoryRouter>)
  await userEvent.click(await screen.findByRole('button', { name: approvalName }))
  fireEvent.click(screen.getByRole('button', {name: 'Change code'}))
  await act(async () => {resolve(new Response(null, {status: 204}))})
  expect(screen.getByText('JKLM-NPQR')).toBeVisible()
  expect(await screen.findByRole('button', { name: approvalName })).toBeEnabled()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})

it('returns through actual sign in to the original pairing query without auto-approval', async () => {
  let authenticated = false
  const request = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    if (input === sessionPath && init?.method === 'POST') authenticated = true
    if (input === sessionPath && authenticated) return signedIn()
    if (input === approvalPath) return new Response(null, { status: 204 })
    return new Response(null, { status: 401 })
  })
  render(<ThemeProvider><MemoryRouter initialEntries={['/admin/connect?code=abcd-efgh&source=forge#verify']}><Routes>
    <Route path="/admin/connect" element={<DesktopConnectPage />} />
    <Route path="/admin" element={<AdminPage />} />
  </Routes></MemoryRouter></ThemeProvider>)
  const link = await screen.findByRole('link', {name: 'Sign in to Viewer'})
  expect(link).toHaveAttribute('href', '/admin?returnTo=%2Fadmin%2Fconnect%3Fcode%3Dabcd-efgh%26source%3Dforge%23verify')
  await userEvent.click(link)
  await userEvent.type(await screen.findByLabelText('Username'), 'synthetic-admin')
  await userEvent.type(screen.getByLabelText('Password', {selector: 'input'}), 'synthetic-password')
  await userEvent.click(screen.getByRole('button', {name: 'Enter workspace'}))
  expect(await screen.findByText('ABCD-EFGH')).toBeVisible()
  expect(await screen.findByRole('button', { name: approvalName })).toBeEnabled()
  expect(request.mock.calls.filter(([input]) => input === approvalPath)).toHaveLength(0)
  await userEvent.click(await screen.findByRole('button', { name: approvalName }))
  expect(await screen.findByRole('status')).toHaveTextContent('Forge connected')
  expect(request.mock.calls.filter(([input]) => input === approvalPath)).toHaveLength(1)
})
